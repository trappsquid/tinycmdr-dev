# tinycmdr: what it actually is

<img src="../assets/tinycmdr-helm.png" alt="" width="96">

<!-- measured:header:start -->
Working definition of v1.2.16, the tree this document ships with. Every number in
section 1 and section 3.2 is rendered from the code by
`maintenance/measured-block.py` - `tests/test_measured_doc.py` fails when the
committed numbers disagree with the tree, so they cannot rot. Section 6 is a
comparison against projects other people maintain, and every claim about those
projects is labelled with where it came from.
<!-- measured:header:end -->

Short version: tinycmdr is a single-file, single-process agent that lives on each machine and is
driven from its built-in browser page, CLI, Mattermost, or Telegram — against frontier cloud
reasoning APIs or self-hosted local models. It is an operator's agent, not a coding agent. Its distinguishing work is
the runtime around the model call: budgets, a stall watchdog, an advisory repeat reminder, check-ins,
mid-run steering, truthful stop and restart semantics, and prose runbooks it reads on demand.

## 1. Measured surface

<!-- measured:surface:start -->
```
code                58,751 lines / 2.76 MB in ONE file, no package, no framework
dependencies        3 required (requests, mmpy_bot, mattermostautodriver); 3 optional
                    (croniter for `schedule`; rich + prompt_toolkit for the console)
                    - 6 lines in requirements.txt, none of them a framework
processes           one; no daemon, no gateway, no database
interfaces          Mattermost bot (DMs + @mentions), Telegram DM, `--once "task"`,
                    and `tinycmdr` itself: the PAGE (a bare invocation opens the
                    web UI) or a terminal session (`tinycmdr cli` / `--cli`
                    inline cards, `--app` full-screen); a host with no chat
                    token still gets the page and the console
core tools          22, 14 of them always-on; the rest answer by name (section 2)
custom tools        4 example tools ship in ./tools/ (native .py, register-style .py,
                    <name>.tool.json); a working box's own drop-ins load from the same
                    folder, and the agent writes its own with create_tool
chat commands       25 CLI verbs, 17 chat verbs (section 3.1)
prose skills        1 runbook folder(s) ship in ./skills/ (SKILL.md, read on demand)
tests               68 suites / 62,503 lines / 6,707 checks that need no model, plus a graded
                    set of 22 tasks against a real endpoint (9 support scripts;
                    run_all.py is the gate)
config              config.json, 7 blocks: llm 33, telegram 4, mattermost 6, web 6, search 4, agent 150, computer_use 9
                    (all of section 3 is configurable)
state on disk       sessions/*.json (per channel), memory/ (OKF knowledge),
                    notes.md (legacy, still read), jobs.json (cron), uploads/, logs
```
<!-- measured:surface:end -->

## 2. Tool surface

```
shell           run a command on this machine (bash / PowerShell), per-call timeout
execute_code    run Python in a subprocess (killable on timeout or a stop)
read_file       read text, including UTF-16 and null-padded files
write_file      create/overwrite a file
edit_file       exact-string replacement, automatic .bak
apply_patch     multi-file patch (*** Begin Patch / *** End Patch), pre-validated before write
search_files    content and filename search (a regex walk of the tree; no external binary)
fetch_url       fetch and strip a page to text (off-LAN gated like search)
web_search      configured provider chain (anysearch ships; searxng/your own are added), off-LAN gated
create_tool     the agent writes a new tool; hot-loaded, live on the next call
list_tools      list what exists, core and custom
schedule        cron entries (croniter) for recurring jobs
memory          durable knowledge as an OKF bundle (memory/*.md): add, update,
                deprecate, forget, read, search, list; the index rides every prompt
render_ui       draw an A2UI v1.0 card in the web page (this build's own catalog)
a2a             call another A2A agent (list/card/send); exists only when configured
mcp             list, inspect or call a configured MCP stdio server; same rule
search_sessions past conversations, across channels
delegate_task   sub-agent with a fresh context for one subtask
skill           list, read, or search the prose runbooks
send_file       attach a file to the chat the operator is reading
find_tools      ask for a tool by name or by what it does; a category returns a shelf
plan            the run's own plan, sent on Call 1 and on mid-run changes, milestones, or drift via the trailing tool-result footer
experiment      what this box has already tested, so an arm is not run twice
ask_user        one blocking question to the operator, and the run stops for the answer
```

Four more tools exist only when `agent.build_tools` or `agent.done_gate` is on. When off
they are not registered at all, so the default tool surface and the fixed prompt are unchanged:

```
submit_done     run a check command, require its exit code, and refuse completion on a fail
run_tests       run a test/build command and inject only the failure summary, capped to the window
changes         list the files this run changed, diff one, restore one to its pre-run content
build_project   run a project's build incantation, name the artifact, optionally attach it
```

Custom tools are the extension path, and there are three shapes to write one in: a native `.py`
(NAME, DESCRIPTION, SCHEMA, `run(args, ctx)`), a register-style `.py` that calls
`registry.register()` at import, or a `<name>.tool.json` manifest that runs any script in any
language with the arguments on stdin. A hand-dropped file loads at the NEXT START (`create_tool`
writes one that is live at the next call). A `.ps1` in `./tools/` is NOT a tool - the loader reads
`*.py` and `*.tool.json`. The four shipped starter tools cover GUI automation (`computer_use`, backed by the pinned
`cua-driver` binary and paired with the shipped starter skill `skills/computer-use/SKILL.md`),
fuzzy-anchor edits (`patch`), detached background processes (`process`), and custom tool
scaffolding (`toolsmith`).

## 3. The runtime around the model call (the distinctive half)

This is where most of the code and most of the tests are. All of it is
config-driven, and each item below exists because something went wrong in the field first.

### 3.1 Commands: `/tinycmdr <verb>` in chat, `tinycmdr <verb>` in a shell

One word for both, because I got tired of being asked which one to type:
same verbs, same behaviour, whichever door you are at. Chat needs the prefix (a client
only sends `/`-lines that match a registered command); a shell does not. A bare
`tinycmdr` in a shell opens a session, because that is what a person at a keyboard
means by it.

```
new / reset      fresh session for this conversation
save / fork      export this conversation to a file / branch it into a copy
stop             stop the run, with truthful states (stopping / already flagged / nothing running)
undo [N]         drop the last N exchanges
rewind [N]       undo the last N exchanges and restore their file edits
retry            run my last request again
bg <task>        run it in the background
pause            hold new tasks until resumed (`pause off`)
plan             read-only planning: look, don't touch, then approve
model            show, list or switch the model (`list` numbers them; a number switches;
                 `--global` for every conversation); `help` lays out the endpoint words
                 (`add`/`remove`/`endpoint`/`failover`)
reasoning        how hard it thinks, for this conversation
config           get, set, unset or list settings - e.g. `config set agent.max_steps 40`
limits           cap concurrent requests and sub-agents; the widths are automatic from the
                 endpoint's own answer (llama.cpp /props, SGLang, TGI), `requests N` /
                 `subagents N` pin one, `tokens` / `ceiling` cap a child and the retry a
                 cut-off call may make, and `limits` shows what is running and queued
approvals        view, grant (`session`, timed like `30m`, `always`, or `unrestricted`), or
                 clear confirm-gate approvals (`approvals clear` asks again)
search           web-search providers, egress (`allow`), mode (`off|manual|proactive|strict`), add/remove, test
websearch        block or toggle web-search steering (`on|off|manual|proactive|strict|default`, optional `--global`)
hosts            list linked cohort boxes configured in `agent.a2a_remotes`
to <host> <msg>  send a message directly to another cohort box without a local LLM call
status           this host: model, context, limits, uptime
doctor           what is configured and what is missing (exits 1 when it is)
health           one line + exit code, no network (for scripts)
logs [n]         the tail of this host's log
proc             the bot's processes and children
clean            sweep stale files (spins, spills, uploads)
failures         the recent failures this host recorded
restart          hand the process over to whoever supervises it, then come back
update           update from the published release, then restart onto it
version          the version running here
help             this list (`h` in a shell)

Shell-only management (`tinycmdr help` prints these; a chat lane refuses them by name
and lists what it can run):
setup            the wizard: model, chat lanes, the page, web search
token            where the secrets live; `token set NAME` reads one value from stdin
web              the page: check it answers first, then print the tokenized link
computer_use     manage the pinned cua-driver desktop backend (`computer-use install|doctor|permissions|status`)
run              start the agent in this window, exactly as the file does
quit (kill, exit)
                 take THIS install down: stop its service, then its processes
model setup      the model wizard - it asks for the API key with the echo off, so it can
                 only run in a shell (chat runs the verb's other words with flags)
update <src>     put a newer build in place by hand (file, zip or folder); `clean --yes`
```

### 3.2 Budgets and limits (defaults from `config.example.json`)

<!-- measured:budgets:start -->
```
max_steps 250                 hard stop on tool calls per run
max_minutes 75                wall clock per run
shell_timeout 300             per command
tool_output_max_chars 10000 what a tool may hand back into context
max_context_tokens          context budget, with `context` reporting the fill
history_exchanges           session depth kept in the prompt
max_parallel 0                   requests in flight per endpoint; 0 = ask the endpoint
max_subagents 0                  sub-agents at once; 0 = follow requests, child cap 16384
max_queue 8                       requests may wait, then one fails fast; 0 = no bound
memory caps: index / per-concept / max_concepts (OKF); notes_max_chars legacy
```
<!-- measured:budgets:end -->

### 3.3 Failure handling (the part most harnesses do not have)

```
repeat reminder     consecutive identical (tool, args) calls emit an advisory notice at
                    configured thresholds [3, 5, 8] on the trailing tool result without blocking
                    execution or aborting the run; ask_user and live process polls reset the chain
stall watchdog      warn at 8 minutes without progress, abandon the run at 20 and say so
check-ins           every 5 minutes (or N steps) one status line, tool lines merged, colour-coded:
                    green = model narration, amber = tool ran, red ONLY on failure
infrastructure      endpoint unreachable/rejecting files a red Done line instead of a fake answer
                    failure is not silently converted into prose
failover            primary plus ordered fallbacks; a local failure does not fall through to the
                    internet unless allow_cloud_fallback says so (a privacy gate, not a preference)
search              a configured provider chain (search.providers: anysearch ships; a
                    searxng box or your own entry is ADDED - `tinycmdr search add`);
                    ON by default - the installers ask, and setup asks - with
                    search.allow_cloud_egress as the opt-OUT: set it false and every off-LAN
                    provider is REFUSED (fetch_url too), the same gate failover uses one lane
                    over. A searxng entry on the LAN never needs the flag, so a host that
                    wants search without leaving its network keeps it on either way
streaming           streamed model calls, with an idle bound so a trickling endpoint is bounded;
                    against a llama.cpp endpoint (confirmed by its own /props reply) it also asks
                    for prompt-progress events, so a long prefill reads "reading prompt · 42%"
                    instead of minutes of silence - and those request fields are NEVER sent to a
                    provider that is not that server. This changes what the WAIT looks like, not
                    how long it takes: prefill measured the same 425-431 tok/s either way
catch-up            after a restart, sweep the last 30 minutes of its own channel
restart             /tinycmdr restart hands the process to the supervisor and announces when it is back
stop                idempotent; reads on the listener thread even while a wedged worker owns the
                    channel; "nothing running" is only said when that is true
```

### 3.4 Context and memory model

```
sessions/          one JSON per channel; a conversation is a channel, so no bleed between them
memory/            OKF knowledge bundle, one markdown concept per durable fact; index.md rides
                   in the prompt, a concept is read on demand (provenance, trust, lifecycle)
notes.md           legacy memory from before the bundle: still read into the prompt, no longer
                   written by a tool
search_sessions    recall across channels, no embeddings, no vector store
compact/compress   in-run context compression, keeping the recent tail
delegate_task      sub-agent with a throwaway context (one level only, refuses to nest), inherits
                   the conversation's model
skills             prose runbooks, indexed by folder, read on demand rather than carried in the
                   prompt (the fixed prompt cost is what motivated the whole build)
```

### 3.4a The small-window path (`<= 16,384` tokens)

For a weak model on a small local slot (`<= 16,384` tokens), what a tool result may inject and
whether non-core schemas stay hidden follow the served window — while larger cloud or local
windows (`> 16k`, with a 131,072-token off-LAN assumed floor) send all 21 core schemas and never
shrink `mem_limit_chars` below configured defaults:

```
mem_limit_chars    tool output, fetch, notes and carried results are capped at configured defaults
                   for large windows, or tighter window bands when configured; never below 512
mem_limit_num      digest_lines scales with small windows (window // 400, never below 8)
window_profiles    llm.window_profiles names caps per WINDOW BAND, for a small local slot whose name
                   says nothing about its window; config.example.json ships `window_profiles: {}` by
                   default so large windows are not clamped
landing            at the budget cap the model is asked for a fixed skeleton - ROOT CAUSE /
                   CHANGED / STATE / UNFINISHED, then VERIFIED - and that final call is clamped
                   to window // 4 like every other call, instead of trusting final_max_tokens
spilled results    the lines that name a cause are lifted out of the dropped middle and ride
                   inline, so recovering a log tail is not a second call on a slow endpoint
test output        run_tests and submit_done keep only the failing test names, compiler errors
                   and assertion lines, under the same window cap, and say what was omitted
failed calls       are shown the last call to the same tool that worked: the SHAPE of a call,
                   never a note about a cause (which is attached only to failures, on purpose)
```

### 3.5 Safety, as configured today

```
allowed_users       deny by default: only listed Mattermost or Telegram users are answered
blocked_patterns    regex blocklist before execution (shipped example blocks rm -rf / and mkfs)
confirm_patterns    optional chat yes/no gate for commands the operator picks
tool_output caps    what a tool may inject back into the context
redaction           .env secrets and SUDO_PASSWORD stripped from child subprocesses (`agent.expose_env`
                    opt-in), scrubbed from logs, reasoning_content, and archived transcripts
web page auth       token-gated via HttpOnly cookies (no token in localStorage or URL query)
release updates     SHA256SUMS + Ed25519 SSH signature (`SHA256SUMS.sig` via `release-pubkey.pub`)
taint & overlays    per-run web quarantine reset with 24h artifact taint; Tailscale/WireGuard/CGNAT
                    (`100.64.0.0/10`, `.ts.net`, `.wg`, `web.private_cidrs`) and DNS-pinned `fetch_url`
                    pass the private-destination confirmation gate
lan destinations    a confirm-tier approval: yes/no/session/always, kept with the other
                    approvals; a command allow-all does not open the network
```

A private or local destination (including Tailscale/WireGuard/CGNAT overlay peers and `fetch_url`
hostnames resolving to private IPs) is a confirmation, not a setting: public page reads are free
(with per-hop DNS validation and IP pinning against DNS rebinding), and the first time a run needs
a device on a private network it asks the same question every guarded command asks - yes, no, this
session, or always (or a typed duration like `30m`, or `unrestricted`) - and "always" remembers
that one address in the approval store. Operators can also pre-approve a session, a time window, or
unrestricted mode with `approvals` (or `--unrestricted` / `--approve-for 30m` on the CLI). The
model cannot approve itself, no key has to be found, and the refusal never prints one.

What that is not: a sandbox. There is no container, no seccomp, no capability drop, no per-tool
permission model. The agent runs as the login user on the host, with that user's rights. The blocklist
is a regex, so obfuscation beats it, and untrusted text that reaches the model (a fetched page, a
chat message) can ask it to run something. That is stated plainly in the shipped documentation
because it is the real threat model.

### 3.6 Build-in-code (opt-in, default off)

The originating failure: a run asked to build a 3D game from a reference image produced a
buggy prototype and stopped early. Nothing defined "done" beyond the model's word, the
build's output had flooded the window, no plan was required before the first write, and
there was no way to review or undo what the run had changed. Four tools and two gates are
the ratchet for that, and all of them are off on a clean unpack:

```
agent.build_tools   registers submit_done, run_tests, changes and build_project as hidden
                    tools; the default tool surface and the fixed prompt are unchanged
agent.done_gate     once a run has changed files, a completion answer without a PASSING
                    submit_done is challenged once, then delivered with the unverified fact
agent.build_mode    a mutating call (write/edit/create_tool, a side-effecting shell or
                    execute_code) is refused with "plan first" until the MODEL records its
                    own plan; the request-derived plan does not count, read-only calls never
                    block
```

`submit_done` runs a check command through the shell door and requires its exit code;
`run_tests` returns the failure-shaped lines under the window-scaled cap; `changes` keeps
one pre-run snapshot per path (not the rolling `.bak`) and can restore it; `build_project`
runs the common incantation, finds the artifact and can hand it to `send_file`. Shell writes
are outside the change ledger on purpose, and the tool says so rather than implying cover.

The eval's `build_cli`, `build_game` and `replication` tasks are the scoreboard for this
surface; each has a machine check (`--selftest`, a supplied conformance test) plus the
required plan/submit_done calls.

## 4. Design choices, and why

```
no framework        the framework it replaced cost 16K+ tokens before the first tool call; this one
                    measures ~2.6K est tokens AS SENT on a clean unpack with `tool_disclosure`
                    on by default (`~4.0K` with all 21 core schemas loaded; section 4.1 has both
                    the current build and historical numbers). Each prose runbook costs one
                    index line - name plus description - and each custom tool costs its NAME on
                    its shelf's line (5.7 chars per tool measured at 80 tools), with its schema
                    revealed on demand when disclosure is active. On a prefill-bound local
                    model or cloud API, keeping the static prefix stable lets KV caches hit
                    across multi-step runs.
one file            auditable end to end by one person; you can read the whole agent
no database         sessions/jobs/notes/tasks are JSON/text next to the bot
no daemon           the bot IS the process; systemd / launchd / a scheduled task supervises it
one bot per host    one token, one identity, one machine; DMs are unambiguous
chat as the UI      Mattermost is the operator's existing tool; a bot account per machine
prose skills        runbooks the agent reads when relevant, rather than code it must be rebuilt for
self-written tools  the agent extends itself, and the new tool is live on the next call
```

### 4.1 How the overhead figure is produced

`maintenance/measure-prompt.py` prints both legs - the estimator and, when the endpoint
serves it, the endpoint's own tokenizer - and it is the command to re-run after any prompt
change:

```
python maintenance/measure-prompt.py                  # this box's endpoint
python maintenance/measure-prompt.py --tokenize URL   # any OpenAI-compatible /v1 root
python maintenance/measure-prompt.py --tokenize ""    # no endpoint: est_tokens only
```

    live    this install: ./tinycmdr.py with ./config.json, measured from this install's
            directory - skills, drop-in tools, notes and the AGENTS.md/CLAUDE.md context
            files found there, i.e. what a request from this box pays
    clean   a staged unpack: tinycmdr.py with tests/fixture-config.json, measured from its
            own staging directory - no skills, no drop-in tools, no context files, i.e.
            what a fresh unpack's first request pays

Measured on clean unpack of **v1.2.14** with `est_tokens` (content-aware, the tree's own)
with `tool_disclosure` on by default, a trimmed minimalist system prompt, and lean core schemas
(`~2.6K` default, `~4.0K` with all 21 core schemas loaded), alongside earlier baselines for provenance:

```
                        est_tokens                          endpoint tokenizer
clean unpack (v1.2.14)  2,612  (476 + 2,136, 13 schemas)    ? (3,997 with all 21 schemas)
clean unpack (v1.2.6)   4,530  (2,463 + 2,067, 13 schemas)  ? (5,803 with all 21 schemas)
clean unpack (v1.2.5)   7,004  (2,316 + 4,688, 21 schemas)  ? (tool_disclosure=false baseline)
clean unpack (10-22)    4,622  (2,594 + 2,028, 11 schemas)  — (tool_disclosure=true baseline)
clean unpack (10-05)    4,116  (2,358 + 1,758, 11 schemas)  —
earlier trees           1.0.16 -> 5,333 est   1.0.30 -> 4,802 est   1.0.31 -> 4,301 est
                        1.0.34 -> 4,145 est / 3,462 real (clean unpack, 2026-09-27)
```

With `tool_disclosure` on by default and a lean system prompt, clean unpack stays ~2.6K est tokens
with the remaining 8 core tools plus drop-in tools revealed on demand via `find_tools` or direct
call (or set `tool_disclosure: false` for all 21 schemas at ~4.0K est tokens). Four CI ratchets
track every layer of the static prompt on every commit so it cannot quietly bloat back toward
framework size:

- **Clean system-prompt prose (`<= 2,600 est`, currently ~476)**, **clean default fixed prompt (`<= 5,000 est`, currently ~2,612 with 13 core schemas)**, and **clean all-21 total (`<= 6,300 est`, currently ~3,997)** plus README headline agreement (`±0.4K`) in `tests/test_contracts.py`;
- **Staged 32K default (`<= 5,500 est`)**, **small-window 16K disclosing (`<= 5,500 est`)**, and **staged full-registry (`<= 6,600 est`)** in `tests/test_envelope.py`;
- **Always-on core schema block (`<= 7,600 chars`, measured 7,031)**, **all 21 core schemas (`<= 12,200 chars`, measured 11,163)**, and **single core schema cap (`<= 1,000 chars`, fattest `delegate_task` 894)** in `tests/test_safety_surface.py`, plus `5.7 chars per tool at 80 tools` in `tests/tool_index_scale.py` / `tests/test_measured_doc.py`.

The endpoint's own tokenizer is what the model actually
pays (historically ~1.2x lower than `est_tokens`), while `est_tokens` remains the conservative
leg for window fitting.

What a request SENDS is the expression above: the system prompt plus the visible schemas (13
core tools by default under `tool_disclosure`, or all 21 when `tool_disclosure: false`). The
deltas are the interesting part: each prose runbook costs one index line (its name plus the
operator's description, nothing per call), and a custom tool costs its NAME on its shelf's line
(5.7 chars per tool at 80 tools, measured with `tests/tool_index_scale.py`) instead of a schema or
a description line on every call. The live figure moves with the workspace `AGENTS.md`, skills,
and drop-in tools installed, which is why both legs are printed and the public number quoted is
the clean unpack.

One naming note for anyone reading old figures: the pre-1.0 dev tree called itself 1.9.x
(1.9.32 is the last of those, 2026-09-13). Nothing before v1.0.0 was ever tagged or published,
so no released artifact was ever numbered out of order - the first published version is
v1.0.0, and every release since is in the 1.0 line.

## 5. What it does NOT have

Grouped by what a team-managed project would treat as table stakes.

```
Execution safety
  no container or VM sandbox per session (OpenHands runs each session in its own Docker runtime)
  no security analyzer: an action is judged by patterns and a tier table, nothing reads intent
  a coarse authority layer, not a sandbox: agent.approval_mode asks before write- and exec-tier
  tools ('auto', the default, adds no tool-tier prompts; 'unrestricted' or 'yolo' skips
  confirmation prompts while keeping blocked_patterns and tool_policy: deny), agent.tool_policy
  denies or prompts for a whole
  tool by name, and the confirm/blocked/allow patterns match command and write text; a tool no
  table names is exec, so a stricter mode fails closed. It is per tool and per pattern, never
  per path or per argument - the bot's own memory/notes is the one path that must be asked about
  no diff-approval step or sandbox: plan mode (operator approval) and build mode (the
  model's own plan before the first mutation) gate writes, and `changes` reviews and
  restores a run's file edits - none of those is a sandbox

Interop and ecosystem
  an MCP CLIENT (stdio, off until agent.mcp_servers names one; the hidden `mcp` tool
  lists, inspects and calls) and an A2A server (card + JSON-RPC at /a2a) - but no MCP
  SERVER: nothing here answers MCP clients yet
  no ACP/agent-protocol integration, no plugin market
  no LSP or language tooling; no repo map, no symbol index, no call-graph tooling (an Aider
  strength); search is a regex walk of the tree plus the model's own reading
  no native Anthropic/Google message formats: OpenAI-compatible endpoints only. Pointed
  at a direct Anthropic endpoint - whose only chat path is `/v1/messages` - it still
  answers, but two things quietly stop existing: prompt caching (that vendor prices a
  cache read at a small fraction of a write, and nothing is cached over this wire) and
  any reasoning-effort field. Put a translating gateway in front, or an endpoint that
  serves both paths; `tinycmdr doctor` prints the sentence when the host answers
  `/messages` while 404-ing `/chat/completions`
  no browser automation built in (native desktop GUI control ships out of the box via
  ./tools/computer_use.py + pinned cua-driver + skills/computer-use/SKILL.md - docs/computer-use.md)

Agent architecture
  no plan/act phase machine beyond plan mode and build mode, no diff-approval gate, no
  graph or state-machine orchestration
  no nested sub-agents: delegate_task fans out one BATCH of children in parallel (each
  with a throwaway context), and a child cannot delegate further - one level by design
  no parallel worker pool beyond one worker per channel
  no RAG or vector memory, no embeddings, no document ingestion pipeline
  no voice input/output; in `agent.vision: "auto"`, local endpoints follow `/props` and `/health`
  modalities while off-LAN cloud endpoints skip local probes, optimistically attach images, and
  fall back to text-only automatically if a request returns an `image_url` 400 (computer_use
  hands over the screen at its logical size, once)

Engineering maturity
  no benchmark against public suites (no SWE-bench-style scores, no leaderboard position);
  what exists is its OWN graded set - machine-graded tasks with named failure categories
  (tests/eval_tasks.py, run_eval.py, compare_eval.py; section 1 counts them) - which needs a
  live endpoint, so it is run by hand rather than in CI. A committed scoreboard lives at
  tests/eval_baseline.json; `python tests/run_eval.py --all --baseline tests/eval_baseline.json`
  prints the per-task and per-category delta, and the file records the run-to-run variance that
  makes a single flip a signal rather than a verdict
  no telemetry, no tracing, no structured run records beyond the log and the optional payload dump
  no packaging or upgrade path beyond the archive and the git checkout: version drift is
  detected by file hash
  minimal docs site (`trappsquid.github.io/tinycmdr`) and contributor guide (`CONTRIBUTING.md`).
  Releases are scripted (`maintenance/release.sh` builds three shapes, attaches `SHA256SUMS`,
  and signs `SHA256SUMS.sig` with an Ed25519 SSH key verified by `release-pubkey.pub` by
  default; `.github/workflows/ci.yml` gates macOS, Linux and Windows)
  no multi-user model: one operator, one allowlist, no per-user permissions or quotas
  the suites (section 1) all run WITHOUT a model by design - that is what keeps them fast and
  deterministic; the end-to-end instrument is the graded set above, run by hand
```

## 6. Where this sits in the 2026 harness landscape

The vocabulary settled in 2026. LangChain's definition (March 2026): a harness is every piece of code,
configuration and execution logic that is not the model. Four layers follow from it: the model reasons,
the harness runs one agent, a framework composes several, a platform runs many harnesses for a team.
tinycmdr is a harness, and a deliberately single-layer one: no framework inside it, no platform around
it.

The harnesses people actually compare, as listed on 19 August 2026 (winder.ai):

```
Claude Code        Anthropic, proprietary, TS, Anthropic models only, 142k stars
Codex              OpenAI, Apache-2.0, Rust + TS, OpenAI models only, 107k stars
OpenCode           Anomaly, MIT, TS, 75+ providers including local models, 199k stars
Qwen Code          Alibaba, Apache-2.0, TS, 27.2k stars
DeepSeek Harness   MIT, TS, every component a plugin including the loop, 95k stars in about two
                   days after its 13 Aug 2026 developer preview
Goose, Zed Agent, OpenHands, Pydantic AI Harness    the rest of that nine
Aider              git-native pair programmer, deliberately left out of unattended-run comparisons
                   because it is built for short supervised runs
```

Two standards converged while this was being built: MCP for tools (Anthropic, donated to the Linux
Foundation's Agentic AI Foundation in 2026) and AGENTS.md for instructions (OpenAI's, same
foundation), with the Agent Client Protocol letting harnesses drive each other. tinycmdr's extension
path is a hot-loaded `.py` file and its instructions are SKILL.md folders.

What it speaks (1.0.69 onward): the MCP **client** - stdio servers named in
`agent.mcp_servers`, the stateless 2026-07-28 revision with a one-time `initialize` fallback,
tool discovery and calls through the hidden `mcp` tool, and no tool registered at all when
the map is empty - plus A2A as the door for other agents to drive this box, and A2UI cards
in its own page. What it still does not: an MCP **server** (nothing here answers MCP
clients), and AGENTS.md is read as a context file, not published as the instructions
surface.

Two pieces of framing from that same literature describe this build better than any feature list:

- Osmani's ratchet: anytime an agent makes a mistake, engineer a solution so that it cannot make that
  mistake again, with every rule traceable to a real failure and no rule added before one. Every guard
  in tinycmdr exists because something broke on a box first, and the changelog is the record: the loop
  guard after a tool was re-issued eight times, /stop after it lied about an abandoned run.
- The break-even rule from that comparison: a harness earns its keep once there are around ten
  distinct jobs that can be described in markdown. This one clears it, and how far depends
  on the box: prose skills are per-host and read on demand, not shipped.

And the limitation the same sources name, which applies here: the thing that tells you the choice was
right is an evaluation suite, and it is the piece most often missing. tinycmdr has its own graded
set of 22 tasks against one endpoint and no third-party benchmark, so none of the Terminal-Bench
or SWE-bench numbers in that field can be held against it, in either direction. That is the honest
comparison, not a favourable one.

## 7. Compared with harnesses other people maintain

Claims about other projects come from their own docs or papers, linked in section 9. "Observed"
means read out of this repo.

```
                              tinycmdr (observed)        OpenHands              Claude Code            Aider
-----------------------------------------------------------------------------------------------
shape                         one 58,751-line file,       full platform:         closed-source CLI      CLI pair
                              one process, no daemon      agent server + SDK     + IDE + web
execution                     directly on the host,       per-session Docker     local machine with     local machine
                              as the login user           sandbox runtime        permission prompts
coding work                   incidental: it edits        its core purpose:      its core purpose:      its core purpose:
                              files and runs commands     issues, PRs, tests     code across a repo     diff-based edits
                              when an ops task needs it
provider coverage             OpenAI-compatible           multi-LLM routing      Anthropic + others     many, incl.
                              cloud reasoning + local     (100+ providers)       via gateways           local models
                              profiles & fallbacks
extensions                    .py tools hot-loaded,       MCP, SDK, custom       MCP, subagents,        config + models
                              prose skills                tools, microagents     hooks, plugins
guardrails                    budgets, repeat reminder,   security analyzer,     permission model,      git diff before
                              stall watchdog,             action confirmation    hooks, sandbox        apply, git commits
                              check-ins, confirm gate
sessions/memory               per-channel JSON,           conversation store,    session files,         chat history per
                              memory/ (OKF),              context condenser      CLAUDE.md memory       repo
                              search, no vectors
sub-agents                    one level, throwaway        delegation in SDK      subagents (own         no
                              context                                            context, MCP access)
interfaces                    the page (default),         web UI, CLI,           terminal, IDE,         terminal, IDE
                              Mattermost bot, --app,      IDE, API               headless mode
                              --cli, --once, Telegram DM
ops features                  stall watchdog,             runtime lifecycle      hooks for enforcing    git-native undo
                              check-ins, live             control, security      workflow at commit     and diff review
                              steering, /stop, restart
maturity signal               one operator, 6,537         large team, papers,    vendor-maintained      large OSS user
                              unit assertions             funding, ecosystem     product                base, docs site
```

The four coding harnesses above do a different job from tinycmdr: they are built to
change a repository, and their features follow from that. tinycmdr's peers in shape are self-hosted
chat-driven assistants.

Framework stacks (LangGraph, CrewAI, OpenAI Agents SDK, AutoGen) sit at a different layer: they are
libraries for building graphs of agents, with no opinion about the machine the agent runs on, no chat
surface, no ops runtime. Comparing tinycmdr to them mostly measures "library versus finished tool".

## 8. Where it is genuinely ahead, honestly stated

<!-- measured:readability:start -->
```
fixed prompt overhead     measured by hand in section 4.1 - est_tokens as sent on
                          a clean unpack, plus the endpoint's own count when it
                          answers /tokenize; the command and both legs are there
readability               58,751 lines, one file, no dependency tree to audit
ops runtime               stall watchdog, periodic check-ins, live steering, and a
                          /tinycmdr stop that reports the truth about three different states
self-extension            a new tool is a .py file the agent writes itself, live on the next call
prose skills              the runbooks are plain markdown an operator can read and edit mid-incident
deployment surface        three dependencies, no daemon, no database, works offline on a LAN with a
                          local model server, and the chat server is self-hosted
per-host identity         one bot account per machine, so "which box am I talking to" is never a guess
```
<!-- measured:readability:end -->

## 9. How to say what it is

In the 2026 vocabulary, this is a harness: the code around the model that runs one agent, with no
framework inside it and no platform around it. Its closest widely used peers in shape are
self-hosted chat-driven assistants; its closest peers in job are the coding harnesses, which do
something it was never built to do.

The definition that survives comparison:

> tinycmdr is a single-file agent harness embedded on each machine, driven from its built-in
> web page, CLI, Mattermost, or Telegram. It is not a coding agent and it does not try to be one. It is an operations agent:
> it runs commands, reads logs, edits configs, schedules checks, and reports in chat, under a runtime
> built around budgets, a stall watchdog, an advisory repeat reminder, and honest stop and restart
> semantics. Where a team-maintained harness gives you a sandbox, an ecosystem, and a permission model,
> this gives you a 58,751-line file, three dependencies, and a runtime that assumes things will go
> wrong on a box you cannot see.

The honest limitation, which is what makes the claim credible:

> What it does not have is what a team buys you: a sandbox, a plugin ecosystem, protocol interop,
> benchmarks, and people. It runs as the installing user, unsandboxed, and the blocklist is a regex.

## 10. Sources for the comparison claims

- OpenHands repository and docs: https://github.com/OpenHands/openhands and
  https://docs.openhands.dev/sdk/guides/security (per-session Docker runtime, security analyzer and
  action-confirmation policy)
- OpenHands SDK paper: https://arxiv.org/html/2511.03690v2 (multi-LLM routing, sandboxed execution,
  security analysis as built-in layers)
- Claude Code docs: https://code.claude.com/docs/en/hooks (hooks, subagents, MCP tool access,
  headless mode, permission model)
- Aider docs: https://aider.chat/docs/repomap.html (repository map, git integration, LSP discussion)
- Harness landscape and the nine-harness list with star counts: https://winder.ai/ai-agent-harness-comparison/
  (checked 19 August 2026), including the LangChain definition of a harness, the ten-jobs break-even
  rule, and the evaluation-suite gap
- Anatomy of an agent harness: https://www.langchain.com/blog/the-anatomy-of-an-agent-harness
- Components of a coding agent: https://magazine.sebastianraschka.com/p/components-of-a-coding-agent
- Harness engineering and the ratchet: https://addyosmani.com/blog/agent-harness-engineering/
- Platform layer framing: https://www.mongodb.com/company/blog/technical/agent-harness-why-llm-is-smallest-part-of-your-agent-system
- Agentic AI Foundation (MCP, AGENTS.md, Goose donations): https://www.linuxfoundation.org/press/linux-foundation-announces-the-formation-of-the-agentic-ai-foundation
- tinycmdr's own numbers: this repo, `config.example.json`, `tests/`, and the fixed-overhead figure
  printed by the bot at startup.
