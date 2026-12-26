<div align="center">

  <img src="assets/tinycmdr-chibi.png" alt="tinycmdr" width="190">

  # tinycmdr

  ### An autonomous ops agent for cloud and self-hosted models

  *One Python file · ~2.6K-token fixed prompt (~0.5K system + 13 core tools disclosing, ~4.0K with all 21) · one import at startup · any OpenAI-compatible endpoint — DeepSeek, Qwen, GLM, Kimi, OpenAI, llama.cpp, vLLM, SGLang, or Ollama.*

  [![GitHub Release](https://img.shields.io/github/v/release/trappsquid/tinycmdr?style=flat-square)](https://github.com/trappsquid/tinycmdr/releases/latest)
  [![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-blue?style=flat-square)](#install)
  [![Python](https://img.shields.io/badge/python-3.10--3.12-blue?style=flat-square)](https://www.python.org/)
  [![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)

</div>

---

Runs **on the machine it manages**: you send a task, it uses real tools (`shell`, `execute_code`,
`edit_file`, `fetch_url`, …), narrates its work, keeps state in plain files beside itself.

## Problems → what it does

| The usual harness cost | tinycmdr |
| :--- | :--- |
| 15–30K tokens of harness boilerplate re-prefilled every uncached turn | **~2.6K-token fixed prompt** (`~0.5K` system prompt + 13 core schemas on a clean unpack via `tool_disclosure`; `~4.0K` with all 21 core schemas when `tool_disclosure: false` — CI-ratcheted against bloat; `tinycmdr status` prints this install's) |
| a volatile prefix that invalidates the KV cache every request | static prefix, Call-1 state block, and mid-run delta footers on the trailing tool result (preserving KV caches and interleaved thinking) |
| a looping or stuck model wedging your inference slot | advisory repeat reminder, per-run scan budget, stall watchdog, supervised restart |
| "the UI" requiring a hosted service or an open LAN port | built-in **browser page**, token-gated, loopback by default — or CLI, `--once`, Mattermost/Telegram |
| no way to hand files back and forth | page **uploads** (drag-drop/paste) and **downloads** for files the agent offers |
| upgrade procedures per version | **one update command from every version**; host files never overwritten |
| infrastructure sprawl | no database, no container: one Python file + plain files (plus the optional/default `cua-driver` binary for desktop control) |
| secrets leaking into prompts | tokens live in `.env` only (never `config.json`), stripped from child subprocesses (`agent.expose_env` opt-in) and scrubbed from logs, reasoning, and transcripts |

## Doors

| Door | For |
| :--- | :--- |
| **Page** (default) | live cards, file upload/download, conversation rail, tasks/jobs/log/inventory, and a rail of linked boxes below — browser, phone on your LAN |
| Terminal (`--app`, `--cli`) | ops on the box |
| Chat (Mattermost / Telegram) | steering from anywhere; uploads both ways |
| `--once "…"` | scripts |

One process serves whichever are configured; same sessions, notes, skills, model switches.

## Several linked boxes

The page lists other tinycmdr boxes as a **legion**. A cohort is another box's own page: the rail
grows one row per linked box, shows its version and whether it answers, and clicking the row
**selects that box** — the row is a link, so the click itself changes this tab to that box's page,
which the hub signs in with a one-time code (that box's token never rides the browser URL); the
stage below is that box's own conversation and every
feature is the page itself (cmd- or ctrl-click opens it in a new tab instead). The conversation
rail is grouped **by host**: this box's conversations first, then each linked box's, read from that
box on a slow clock; clicking another box's
conversation takes this tab there and opens that conversation. A page opened from another box's rail
names that box on a return row above PRAETORIUM. Every one of those pages carries the same rail, so
a fleet of boxes is one click apart.

```json
// each box: config.json — the same list everywhere
"agent": {
  "a2a_remotes": {
    "storage":  {"url": "http://storage.lan:8790", "token_env": "COHORT_STORAGE_TOKEN"},
    "workshop": {"url": "http://100.101.2.3:8790", "token_env": "COHORT_WORKSHOP_TOKEN"}
  }
}
```

`token_env` names a variable in that box's `.env` holding the other box's page token — copy its
`TINYCMDR_WEB_TOKEN` value into `.env` under the name you chose (never into `config.json`). The
rail's **ADD COHORT** does that setup for you — a name, the box's URL and its page token, probed
before anything is written — and the block above is the same thing by hand. Each row's **pencil**
reconfigures it: the card is probed with the values you type before anything is written, a new
address or rotated page token lands in the same config and `.env` with no restart, and a blank token
keeps the current one. The row's **×** unlinks it: the entry and the minted
`TINYCMDR_COHORT_<NAME>_TOKEN` line go; a hand-written `token_env` is left alone. Keep one token per
box, so a lost or retired one rotates alone (`tinycmdr token set TINYCMDR_WEB_TOKEN` on that box,
then the other boxes' `.env`). Address boxes on a private network (the LAN, or a
Tailscale/WireGuard overlay) — the link is plain HTTP with a bearer token, and a public address is
warned about at startup.

## Install

**Windows** — PowerShell, no administrator rights:

```powershell
irm https://github.com/trappsquid/tinycmdr/releases/latest/download/install.ps1 | iex
```

**Linux and macOS** — one line; it asks a few questions and writes nothing until you confirm:

```bash
curl -fsSL https://github.com/trappsquid/tinycmdr/releases/latest/download/install.sh | bash
```

Needs **Python 3.10–3.12** (on macOS, `--install-python` fetches one for you). Only a Linux *system* install and a
macOS install with `sudo` ask for root.

| OS | download | then |
| :--- | :--- | :--- |
| Windows | [`tinycmdr-win.zip`](https://github.com/trappsquid/tinycmdr/releases/latest/download/tinycmdr-win.zip) | double-click `INSTALL-WINDOWS.cmd` |
| Linux | [`tinycmdr-linux.tar.gz`](https://github.com/trappsquid/tinycmdr/releases/latest/download/tinycmdr-linux.tar.gz) | `sudo bash install/install-tinycmdr.sh` |
| macOS | [`tinycmdr-macos.zip`](https://github.com/trappsquid/tinycmdr/releases/latest/download/tinycmdr-macos.zip) | `bash install/install-tinycmdr-macos.sh` |

Stable names always point at the newest build. `SHA256SUMS` covers the six archives and the four
scripts, and `SHA256SUMS.sig` signs it: every install ships the release key in `release-pubkey.pub`
and the updater verifies the signature with it by default, so a replaced release is refused, not
just a corrupted one. `agent.release_pubkey` overrides it for a host with its own key:

```bash
base=https://github.com/trappsquid/tinycmdr/releases/latest/download
curl -fsSLO $base/tinycmdr-linux.tar.gz && curl -fsSLO $base/SHA256SUMS
sha256sum -c SHA256SUMS --ignore-missing     # macOS: shasum -a 256 -c SHA256SUMS
```

<details>
<summary><b>Unattended installs, every switch, a second install on one host</b></summary>

**Linux.** `--mode user|system`, `--yes`; a run with no terminal never asks. **macOS** has one
kind of install — a per-user launchd agent, `--no-launchd` to skip it — so it takes `--yes` and
has no `--mode`. Every question has a switch: `--mattermost-url`, `--allowed-user`,
`--telegram-token`, `--telegram-ids`, `--model-base-url`, `--model`, `--python`, `--web-host`, `--web-port`,
`--web-token`, `--no-web`, `--no-path`, `--skip-computer-use`.

**A second install on one host** needs its own identity: `TINYCMDR_SERVICE=tinycmdr-work …` on
Linux, `--label com.tinycmdr.work` on macOS, `-TaskName` on Windows.

**Windows** — `INSTALL-WINDOWS.cmd` asks the same questions when run bare:

```text
-InstallDir <folder>   somewhere other than %USERPROFILE%\tinycmdr
-TaskName <name>       the autostart entry this install owns
-NoPath                leave the user PATH alone
-SkipTask              files only: no autostart
-VerifyOnly            report on an existing install, change nothing
-Uninstall [-Force]    stop it, remove the folder and the autostart entry
-AsService             boot-start task instead of a logon shortcut (elevated shell)
-TelegramToken <t>     a Telegram bot token
-TelegramIds <ids>     your numeric Telegram id(s)
-AddEndpoint <spec>    another endpoint, repeatable: "<base_url>;<model>;<alias>;<key>"
-AddSearch <spec>      another web-search provider, repeatable:
                       "<url>;<kind>;<label>;<key>" - kind defaults from the host
                       (anysearch, else searxng); a key is optional
-WebHost <addr>        page bind: 127.0.0.1 (default) or 0.0.0.0
-WebPort <p>           page port (default 8790)
-NoWeb                 install without the page
-SkipComputerUse       do not install the cua-driver desktop backend
-NonInteractive        ask nothing
```

Mac day-to-day notes: [`install/README-macos.md`](install/README-macos.md).
</details>

## Start

```bash
tinycmdr setup        # once: endpoint, chat gateways, search consent
tinycmdr              # the page, opens in your browser (the default door)
tinycmdr cli          # the console alone: this folder, inline cards, no page
tinycmdr --app        # the full-screen session alone, no page
tinycmdr --once "…"   # one task, then exit
tinycmdr --no-web     # the page off for this run (the lanes/service only)
```

**Keys (session):** `Enter` send · `↑`/`↓` line, `PgUp`/`PgDn` page, `Ctrl-Home`/`Ctrl-End` ends ·
`Ctrl-C` stop run / quit idle · `Ctrl-D`/`Ctrl-Q`/`Esc` quit · `Ctrl-Y` copy newest item (again:
walk back) · `Ctrl-B` copy transcript. Wheel scroll: `TINYCMDR_APP_MOUSE=1`.

**Page:** token-gated always (`TINYCMDR_WEB_TOKEN` in `.env`; the installer mints one, and so does
the first start of a host that has none — an install that upgraded into the page). `tinycmdr setup`
asks the three things nobody can infer: loopback or LAN, the port, and the token (Enter keeps the
host's own or mints one; a token you bring replaces it — `--web-token <t>` does the same at
install). Loopback by default; `0.0.0.0` puts it on your network — token in cleartext there, so
trust the network. Rotate/reprint:

```bash
tinycmdr token set TINYCMDR_WEB_TOKEN   # empty value mints a fresh one, prints the link
tinycmdr web                            # print the tokenized link (checks the page answers first; opens a browser when there is one)
```

**Chat:** whichever token you configure runs that lane; both → one process serves both.

## Use

`tinycmdr <verb>` in a shell, `/tinycmdr <verb>` in the session and in chat:

| Verb | Does |
| :--- | :--- |
| `status` | version, folder, model, endpoint, context, log, instance |
| `doctor` | check this install, name what is wrong (exit 1) |
| `health` | one line + exit code, no network |
| `model` | picker; `model setup` wizard; `model endpoint [<url>]` read/fix; `model use/add/remove` |
| `logs [n]` · `version` · `proc` | log tail, version, process + lock state |
| `update` | fetch the published build (`update <file\|zip\|folder>` by hand) |
| `clean` · `token` · `config get\|set <dotted.key>` | folder junk, secrets, config.json |
| `limits` | concurrent requests and sub-agents: automatic from the endpoint's own answer, `limits requests N` pins one |
| `computer-use` | `install`, `doctor`, `permissions`, `status` for the pinned `cua-driver` desktop backend |
| `hosts` · `to <host> <msg>` | list linked cohort boxes and message one directly over A2A without a local LLM turn |
| `restart` | through this host's own door (launchd, systemd, Task Scheduler) |
| `/stop` in the session/chat | cancel the run now |
| a plain message mid-run | steer: folded in at the next step |

**Your local network:** the bot starts with no LAN access. The first time a task needs a
device on your network — a router, a NAS, a printer — it asks for approval the same way it
does for a guarded command: yes, no, `session` (this conversation) or `always` (never ask
again for that address). Tailscale, WireGuard, and CGNAT overlays (`100.64.0.0/10`, `.ts.net`, `.wg`, `web.private_cidrs`) plus DNS-pinned `fetch_url` targets go through the same private-destination confirmation gate. Answer in the page or in chat; nothing to configure.
`tinycmdr approvals` shows what you allowed, and `approvals clear` revokes it. You can also grant approvals up front for a conversation (`approvals session`), a time window (`approvals 30m`), or unrestricted execution without prompts (`approvals unrestricted [session|30m|always|off]`, or `--unrestricted` / `--approve-for 30m` on launch).

## Extend

| Drop this | Get this |
| :--- | :--- |
| `skills/<name>/SKILL.md` (YAML frontmatter: name + description; optional `globs:`, `always: true`, and `hide: true` for operator-only, then the runbook) | live next message; one prompt-index line, read in full only when relevant; an operator-only runbook opens only when the operator names it |
| `tools/<name>.py` or `<name>.tool.json` | callable next call; listed by name and shelf, descriptions one `find_tools` call away |
| `create_tool` | the agent writes its own |

Flat as it grows: ~5.7 characters of tool index per tool at 80 tools.

## Build-in-code

Off by default. Turn on the verification workflow for a box that builds things:

```bash
tinycmdr config set agent.build_tools true     # submit_done, run_tests, changes, build_project
tinycmdr config set agent.build_mode true      # plan before the first mutating call
tinycmdr config set agent.done_gate true       # a changed run needs a passing submit_done
tinycmdr restart
```

`submit_done` runs a check command and requires its exit code before the run can call the
job complete; `run_tests` returns only the failure-shaped lines under the window cap;
`changes` lists, diffs and restores what this run wrote; `build_project` runs the build,
finds the artifact and can attach it. The four tools are hidden until the gate is on, so a
host that does not ask for them pays nothing in the fixed prompt.

## Update

```bash
tinycmdr update      # fetch the published build (verified against SHA256SUMS)
tinycmdr restart     # start running it (chat restarts itself)
```

Never overwrites `config.json`, `.env`, `soul.md`, notes, `tools/`, `skills/`, `theme.toml`.
A missing `theme.toml` or `soul.md` is recreated from the shipped default
(`theme.default.toml`, `soul.example.md`) on start; an edited one is never touched.
An old or broken install updates with the same command (the launcher falls back to the published
`update.sh` / `update.ps1`).

## Remove

| OS | Command |
| :--- | :--- |
| Windows | `UNINSTALL-WINDOWS.cmd` (double-click it in the install folder), or `INSTALL-WINDOWS.cmd -Uninstall -Force` (+ `-InstallDir <folder>` if not default) |
| Linux | `sudo bash ~/tinycmdr/install/install-tinycmdr.sh --uninstall` (+ `--mode user`) |
| macOS | `UNINSTALL-MACOS.command`, or `bash ~/tinycmdr/install/uninstall-tinycmdr-macos.sh --uninstall` |

Your Mattermost bot token is not touched; revoke it in **Profile → Security → Personal Access
Tokens**.

## Develop

This repository is the runtime - `tinycmdr.py`, the installers, the examples and the assets.
Development happens in [`trappsquid/tinycmdr-dev`](https://github.com/trappsquid/tinycmdr-dev),
which carries the full history, the release tooling and the suites that grade it; from this
checkout `python3 tinycmdr.py doctor` is the check you have, and `tinycmdr doctor` on an installed
box is the same command.

What it is, measured — surface, budgets, failure handling, comparisons:
[`docs/tinycmdr-what-it-is.md`](https://github.com/trappsquid/tinycmdr-dev/blob/main/docs/tinycmdr-what-it-is.md).
The GUI tool's host notes (`cua-driver`, macOS `CuaDriver.app` TCC grants, Windows/Linux notes, vision checks):
[`docs/computer-use.md`](https://github.com/trappsquid/tinycmdr-dev/blob/main/docs/computer-use.md).

## History

This repository is the install surface: it starts at the tree released as **v1.0.87**, and its
release carries the artifacts. The project's full history, its tags, its development tree and the
note explaining the 2026-10-07 sanitisation of that history live in
[`trappsquid/tinycmdr-dev`](https://github.com/trappsquid/tinycmdr-dev) — including how to check
that the sanitisation did not touch shipped code (the v1.0.87 archives are byte-identical to the
ones published before it). Releases are signed with an Ed25519 SSH signature (`SHA256SUMS.sig`), verified by default against the shipped `release-pubkey.pub`.

## License

MIT. Free and open source for personal and enterprise hardware.
