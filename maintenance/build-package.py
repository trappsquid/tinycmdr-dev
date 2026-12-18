"""Build the shippable tinycmdr package for a new host (Windows or Linux).

    python maintenance/build-package.py            # -> dist/tinycmdr-<v>-win.zip
                                                  #    dist/tinycmdr-<v>-linux.tar.gz
    python maintenance/build-package.py --list     # just show what would ship

Design rules, in order of importance:

1. NOTHING host-specific ships. No .env, no config.json, no logs, no session
   history, no notes/ledger, no Mattermost ids. The build FAILS if
   it finds any of them — a leak here is a leak onto every host you install on.
2. Everything needed to reach a working install ships: the app, the config and
   env templates, the skills, the tests, and the installer.
3. The manifest records what shipped, so an installed host can be compared
   against the package it came from.
"""
import argparse
import ast
import hashlib
import json
import pathlib
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

# Which files in a package must carry the execute bit on Unix. ONE list, because three
# places set modes (the fleet zip, the tarball, the macOS zip) and a predicate written out
# three times is how `tinycmdr` shipped non-executable in the published macOS package
# (measured 2026-09-25: the entry is mode 0644, and a reader
# who installs it gets "Permission denied" from the door - for the user AND for sudo,
# because execve wants one execute bit for every user). The launcher has no extension, so
# a `.sh` test can never catch it; and it is the ONE file the /usr/local/bin shim execs.
EXEC_NAMES = ("tinycmdr", "tinycmdr.py")


def wants_exec_bit(path):
    """True for the launcher, the app and every shell script in a package.

    Callers hand this three shapes: a Windows Path (the staging tree), a POSIX
    archive name, and a str with either separator. Normalise first - with
    backslashes left in, "C:\\...\\tinycmdr" is ONE component to PurePosixPath and
    the launcher silently kept its 0644 (measured 2026-09-25: the tarball was right
    and the zips were not, from the same predicate).
    """
    p = pathlib.PurePosixPath(str(path).replace("\\", "/"))
    return p.name in EXEC_NAMES or p.suffix in (".sh", ".command")


def write_zip(stage_dir, zip_path, skip=()):
    """Write one staged tree as a zip with real Unix file modes. ONE writer, called by
    both the Windows/Linux zip and the macOS zip.

    `skip` names the package-relative paths this container must not carry (the
    per-platform prune: PLATFORM_FILES / platform_skip()). Empty means the whole tree,
    which is what a caller grading the writer rather than one container passes.

    The file-TYPE bits are load-bearing. `external_attr = mode << 16` carries permission
    bits only, so a reader who expands the package with Finder (Archive Utility is
    `ditto -x -k`) got every file as -rw-r--r-- whatever mode the build recorded -
    INSTALL-MACOS.command, UNINSTALL-MACOS.command and the extensionless `tinycmdr`
    launcher all came out non-executable (measured 2026-09-26 on the published
    tinycmdr-macos.zip; plain `unzip`, which is what the curl door uses, rebuilds 0755
    from the permission bits and hid the bug for as long as it existed). S_IFREG
    (0o100000) plus `create_system = 3` is what marks the entry as a Unix regular file
    carrying those modes. Do not "simplify" either line; maintenance/check-package-modes.py
    extracts the built zip with ditto and fails when the doors are not -rwxr-xr-x.
    """
    skip = set(skip)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(stage_dir.rglob("*")):
            if not f.is_file():
                continue
            if f.relative_to(stage_dir).as_posix() in skip:
                continue
            arc = f.relative_to(stage_dir.parent).as_posix()
            mode = 0o755 if wants_exec_bit(f) else 0o644
            zi = zipfile.ZipInfo(arc, date_time=time.localtime()[:6])
            zi.create_system = 3                    # Unix, or readers ignore the type bits
            zi.external_attr = (0o100000 | mode) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, f.read_bytes())
    return zip_path


# files/dirs that ship, in package-relative form
SHIP = [
    "tinycmdr.py",
    # The watchdog the Windows scheduled task runs. It belongs to THIS package; without
    # it the installer's task points
    # at a file that is not there, which is how boxes ended up with no respawn at all.
    # Only the Windows kit reads it - PLATFORM_FILES hands it to that container alone
    # (measured 2026-10-09: 12.4 KB riding in both POSIX archives that nothing there opens).
    "tinycmdr-supervise.py",
    # The persona seed: who the agent is plus three judgment hints a local model
    # loses without help. Shipped so an operator re-personas by editing one file
    # instead of patching the build (the fallback in the code is the same text).
    # NOT soul.md - that is the host's edited copy, materialized from this seed at
    # first start, so shipping it would land one host's persona on every other host.
    "soul.example.md",
    "requirements.txt",
    "config.example.json",
    ".env.example",
    "README.md",
    # The license travels with every copy - the archive IS a copy, and the README links
    # `LICENSE` from the installed root (A-2026-10-11-01). The product repo's manifest
    # already carried it; the archive half did not.
    "LICENSE",
    # The public half of the release signing key. Every install carries it so the updater
    # verifies SHA256SUMS.sig by default; agent.release_pubkey overrides it for a host
    # with its own key. Public by design - the private key never leaves the signing host.
    "release-pubkey.pub",
    # The door a reader actually finds: it sits in the package root, while the installer
    # itself is one level down and the .ps1 beside it is refused by stock Windows (the
    # script execution policy is Restricted there, so that window closes before it can be
    # read). A root-level .cmd is what a person double-clicks.
    "INSTALL-WINDOWS.cmd",
    # Its removal twin, for the same reason: the uninstall switch lives on a wrapper a
    # reader has to know, and only a .cmd survives a double-click on stock Windows.
    "UNINSTALL-WINDOWS.cmd",
    # The macOS equivalents, and why they exist: Finder RUNS a .command on double-click
    # and opens a .sh in TextEdit, so the Windows door had no Mac counterpart until
    # 2026-09-25.
    "INSTALL-MACOS.command",
    "UNINSTALL-MACOS.command",
    "install/install-tinycmdr.ps1",
    "install/install-tinycmdr.cmd",
    "install/install-tinycmdr.sh",
    "install/install-tinycmdr-macos.sh",
    "install/uninstall-tinycmdr-macos.sh",
    "install/com.tinycmdr.agent.plist",
    "install/README-macos.md",
    # The management door: two ~20-line shims that run tinycmdr.py from the folder
    # they sit in, so `tinycmdr status` works from any prompt without a second copy of
    # anything.
    "tinycmdr.cmd",
    "tinycmdr",
    "maintenance/restart-tinycmdr.ps1",
    "maintenance/restart-tinycmdr.sh",
    # The macOS twin. The macOS installer prints
    # `bash $INSTALL_DIR/maintenance/restart-tinycmdr-macos.sh` as the day-two command and
    # install/README-macos.md documents the same path, but SHIP listed only the .ps1 and the
    # .sh while ALLOWED_MAINTENANCE permitted all three - so the macOS package shipped
    # without the file the reader was told to run, and the installer's copy loop said
    # nothing about the miss (measured 2026-09-26: `unzip -l tinycmdr-macos.zip` had no
    # macOS variant). ALLOWED_MAINTENANCE only ever *permits*; SHIP is what ships.
    "maintenance/restart-tinycmdr-macos.sh",
    "skills",
    # The starter drop-in tools, the shapes doc and the toolsmith. tools/ is
    # otherwise per-host payload and stays banned from directory walks below
    # (FORBIDDEN_DIRS); these five files are shipped source, like soul.example.md.
    "tools/patch.py",
    "tools/process.py",
    "tools/toolsmith.py",
    "tools/computer_use.py",
    "tools/README.md",
    # The brand. The chibi heads the README that sits in every archive, and is the image
    # a link preview falls back to - it must be beside README.md in the package, so the
    # README renders the way its author meant it to. The helm marks the "what it actually
    # is" doc, which lives in the product TREE, not an archive: it is in
    # product-manifest.json's `extra` instead (measured 2026-10-09: 120 KB riding in every
    # download that nothing inside one opens). The masters stay in the repository as
    # source; the 1280x640 social preview is a GitHub setting, not a product surface.
    "assets/tinycmdr-chibi.png",
    # The app rail's brand art: data (braille cells + colours), never ANSI. Derived from
    # the badge master by maintenance/make-brand-art.py; the app degrades to no art when
    # the terminal cannot show braille, so its absence is survivable but dull.
    "assets/tui-rail-badge.json",
    # The curated model catalog: data, not code (the request path never reads it; the
    # add picker uses an id as its key). Without it an install still works - every habit
    # is learned from the endpoint - but the first turn for a known model pays that
    # lesson instead of starting from the documented shape.
    "assets/model-profiles.json",
    # The page's icon: the same badge, squared and flattened, served as /icon.png. A host
    # that wants different art drops its own file at this path; the built-in PNG in
    # tinycmdr.py is the fallback for a tree without assets/ at all.
    "assets/page-icon.png",
    # The page's mark: the same emblem with a transparent plate, served as /mark.png and
    # used by the header and the empty-transcript art, where a square edge would show.
    "assets/page-mark.png",
    # The page's figure: the chibi, content-cropped and resampled with alpha. The empty
    # transcript shows it, and the built-in emblem stands in when it is absent.
    "assets/page-chibi.png",
    # The page's stylesheet and its fonts. THIS LIST MISSED both the stylesheet and the
    # 600-weight face until 2026-10-04: the new page design (1.0.68) added
    # assets/webui.css and assets/fonts/cinzel-600.woff2, the manifest was never told,
    # and 1.0.68/1.0.69 packages served /page.css as a 404 - every install rendered
    # the page as raw unstyled markup (found by LOOKING at the published page; no suite
    # fetched an asset). tests/test_webui_page.py freezes this list against every asset
    # the routes serve, so the next asset the page gains cannot ship half-wired.
    "assets/webui.css",
    # The page's backdrop photo (2026-10-04 - the permanent
    # replacement for the drawn colonnade) plus the bundled OFL fonts - a local page must
    # not need the internet for its own typography.
    "assets/roman-temple-spring.jpg",
    "assets/fonts/cinzel-600.woff2",
    "assets/fonts/cinzel-700.woff2",
    "assets/fonts/inter.woff2",
    "assets/fonts/jetbrains-mono-400.woff2",
    "assets/fonts/OFL-cinzel.txt",
    "assets/fonts/OFL-inter.txt",
    "assets/fonts/OFL-jetbrainsmono.txt",
    # The theme seed: the designer's palette under the default-only name. The host's
    # live theme.toml is materialized from this at first start and is never shipped,
    # so one host's retheme cannot reach another (an update moves this default).
    "theme.default.toml",
]

# Files that belong to ONE platform's kit. The three archives are per-platform downloads
# (tinycmdr-<v>-win.zip, -macos.zip, -linux.tar.gz), so each one carries only its own set:
# another OS's doors have no reader there, and every installer copies the package tree into
# the install folder, so foreign doors used to land on every host's disk too (measured
# 2026-10-09 on the built public win zip: 9 files / 194.1 KB of the other two OSes -
# 103.3 KB macOS, 90.8 KB Linux).
#
# This is a small hand-kept list of the kind the stage() walk deleted once, kept deliberately
# because the alternative (every container carries every door) was measured and rejected.
# Keep it beside SHIP, and when a SHIP file becomes platform-native, add it here in the same
# batch - a name this list misses rides in all three containers again. platform_drift() below
# refuses a name SHIP does not carry (the skip would be a no-op) and a name two platforms
# claim (both containers would drop it).
PLATFORM_FILES = {
    "win": (
        "INSTALL-WINDOWS.cmd",
        "UNINSTALL-WINDOWS.cmd",
        "tinycmdr.cmd",
        # The respawner the scheduled task runs. No POSIX file names it - the POSIX
        # restart helpers and installers were checked, and tests/test_contracts.py
        # derives both sides - so only this kit carries it.
        "tinycmdr-supervise.py",
        "install/install-tinycmdr.ps1",
        "install/install-tinycmdr.cmd",
        "maintenance/restart-tinycmdr.ps1",
    ),
    "macos": (
        "INSTALL-MACOS.command",
        "UNINSTALL-MACOS.command",
        "install/install-tinycmdr-macos.sh",
        "install/uninstall-tinycmdr-macos.sh",
        "install/com.tinycmdr.agent.plist",
        "install/README-macos.md",
        "maintenance/restart-tinycmdr-macos.sh",
    ),
    "linux": (
        "install/install-tinycmdr.sh",
        "maintenance/restart-tinycmdr.sh",
    ),
}


def platform_skip(keep):
    """The package-relative names the `keep` container must leave out."""
    return {rel for plat, names in PLATFORM_FILES.items() if plat != keep
            for rel in names}

# A backup/file that must never be staged, whatever it is called: ".bak" anywhere
# (x.py.bak, x.py.bak-pre256-20260914), "pre" immediately followed by a version
# digit (x.pre-1.9.30, x.bak-pre256-...), and the usual editor leftovers.
BACKUP_RE = re.compile(r"\.bak|\.pre-|(?<![a-z])pre[-_]?\d|\.orig$|\.rej$|~$", re.I)

# things that must never be inside the zip, even by accident
FORBIDDEN_NAMES = {
    ".env", "config.json", "state.json", "jobs.json", "confirm-allow.json",
    "notes.md", "notes-archive.md", "tinycmdr.log", "tinycmdr.lock",
    # The machine atlas is generated ON the host it describes (atlas.md: os, paths, ports,
    # and where things live). Shipping this box's map to another box is worse than shipping
    # none: it is wrong in a way that reads as authoritative.
    "atlas.md",
    # The known-failure library (field-notes.md) is grown ON the host that runs it and is
    # gitignored for exactly that reason. A package carrying one host's copy hands its
    # memory to every other host - and the app reads whatever the host has, so a package
    # never needs to carry one. SHIP listed it until 2026-10-09, on the box this fleet was
    # built from, where the file the operator's own box grows was one build away from
    # riding in every download and every fleet package.
    "field-notes.md",
    # The host's live theme and persona. The package ships the seeds
    # (theme.default.toml, soul.example.md) and the app materializes these two on the
    # host, so a copy inside the zip would overwrite a host's edited file.
    "theme.toml", "soul.md",
}
FORBIDDEN_DIRS = {"sessions", "snapshots", "tools", "tmp", "__pycache__",
                  # Run output, not source: the graded-eval runner writes a jsonl per run
                  # plus a per-task artifact folder, and shipping those put ~400 KB of this
                  # box's own scoring runs inside the public archive (173 of its 191 entries
                  # were test output). The leak gate passed them; a public package
                  # still has no business carrying them.
                  "eval-runs",
                  "dist", ".archive"}
# Makes a host install zero-argument: this fleet's Mattermost host, model
# endpoint and allowed user. Deliberately fleet-specific (that is its point) and
# carries no secrets - the bot token is written to .env at install time.
FLEET_FILE = "install/fleet-defaults.json"
# Fleet-wide keys (search): the same on every host, so they ship in the package and
# the installer writes them into .env. Per-bot keys (Mattermost token, DeepSeek) are
# NOT here - those come from -MattermostToken/-SecretsFile/an existing .env/prompt.
SECRETS_FILE = "install/fleet-secrets.env"
FLEET_WIDE_KEYS = ("ANYSEARCH_API_KEY",)
FLEET_MAY_CARRY = ("mattermost url", "allowed user id", "llm base url")

# What in maintenance/ is generic enough to ship: the restart helpers an install needs.
# Everything else in this folder is host-specific operational scripts - fleet pushes,
# migrations, probes, backups - and stays out.
# This is the SAME list as SHIP's maintenance/ entries, written twice, and the two drifting
# apart refuses the whole build (maintenance_drift() below; it was only a comment until
# 2026-09-26, and the permitted-but-absent macOS restart helper is what the comment missed).
# When you ship a new file from this folder, add it to BOTH, and cut the package in the
# same batch.
ALLOWED_MAINTENANCE = {"restart-tinycmdr.ps1", "restart-tinycmdr.sh",
                       "restart-tinycmdr-macos.sh"}

# Values that must not appear ANYWHERE (they are secrets, or this box's identity)

ENV_PREFIX = "env "
# Ships-as-code files must be neutral too: a host value here would be baked into
# every install, which is exactly how this box's endpoint ended up in the code.
APP_FILES = ("INSTALL-WINDOWS.cmd", "UNINSTALL-WINDOWS.cmd",
             "INSTALL-MACOS.command", "UNINSTALL-MACOS.command",
             "tinycmdr.py", "tinycmdr-supervise.py", "config.example.json",
             "soul.example.md",
             ".env.example", "README.md",
             "CHANGELOG.md", "install/install-tinycmdr.ps1",
             "install/uninstall-tinycmdr-macos.sh",
             "install/install-tinycmdr.sh", "maintenance/restart-tinycmdr.ps1",
             "maintenance/restart-tinycmdr.sh", "launch-tinycmdr.sh",
             "install/install-tinycmdr-macos.sh", "install/com.tinycmdr.agent.plist",
             "maintenance/restart-tinycmdr-macos.sh",
             "tools/patch.py", "tools/process.py", "tools/toolsmith.py",
             "tools/computer_use.py", "tools/README.md",
             "skills/computer-use/SKILL.md")

# --------------------------------------------------------------- public build ---
# Skills that belong to ONE box and must not ride along in a fleet build. They document a
# specific host's key path and a public server address, so installing them on other hosts would
# hand those hosts instructions that cannot work there (and leak that address into every copy).
# Host-local by design, added 2026-09-11.
HOST_SKILLS_SKIP = ("devops/mail-vps-admin", "web/example-blog", "devops/the file share",
                    "web/post-humanizer")

# `--public` produces the package for a public download (a blog
# post): no fleet defaults, no keys, no private runbooks, and a scan that
# FAILS if a single personal string survives.

# The public package prunes operator skills while keeping the shipped starter
# skill(s) listed in SHIPPED_SKILLS. Everything else in skills/ is whatever the
# operator brings.
PUBLIC_PRUNE = ("skills",)
SHIPPED_SKILLS = ("skills/computer-use/SKILL.md",)

# Written to skills/README.md in a public build, so whoever opens that folder
# knows the contract without reading the whole README.
PUBLIC_SKILLS_README = """# Skills go here

tinycmdr ships one starter skill (`skills/computer-use/SKILL.md`, paired with
`tools/computer_use.py`). Anything else you put in this folder that follows the
SKILL.md skill convention is picked up automatically:

    skills/<category>/<name>/SKILL.md      or just   skills/<name>/SKILL.md

SKILL.md must begin with YAML frontmatter carrying a name and a description:

    ---
    name: mail-server-admin
    description: "Use when administering a self-hosted mail server."
    ---

    # Mail server admin

    The runbook: commands, paths, gotchas, in the order you would do them.

How tinycmdr uses it:

  - the model sees one line per skill ("name: description") in its prompt;
  - it reads a skill in full only when the task looks relevant (first 4000
    characters), or searches one for a topic;
  - every other .md in the skill folder is searchable too;
  - a new folder is live on the NEXT message. No restart, no config, no index.

Three things worth knowing:

  - Skills are PER-HOST. This folder is the box's own: an update never
    overwrites it, and it is not part of any commit, so a runbook you write here
    lives on this machine. Copy the folder to another box to share it.
  - COPY the folder in. A symlinked skill folder is invisible to the scanner
    (pathlib does not descend into symlinked directories).
  - The format is the one agent skill libraries use, so folders from those load
    as they are. What does not come with them is their tools: a runbook whose
    steps call a tool this build does not have (a desktop, browser or subagent
    tool, say) is an instruction for a program that is not here. Every skill read
    ends with the list of tools this install does have, and a capability you need
    is a file in tools/ - or one the agent writes with create_tool.

This file is documentation, not a skill. Delete it whenever you like.
"""

# Prose that a public build MAY rewrite (the rest of APP_FILES is code: a hit
# there is a bug to fix by hand, not something to silently rewrite).
PUBLIC_REDACT_DOCS = ("README.md", "CHANGELOG.md")

# Redaction for everything else. ORDER MATTERS: the specific phrases first, then
# the generic shapes, or a broad rule eats the context a narrow one needed.

try:
    from private_rules import PUBLIC_RULES, PUBLIC_FORBIDDEN, SECRET_LABELS
except ImportError as _e:
    raise SystemExit(
        "maintenance/private_rules.py is missing or unreadable (%s).\n" % _e +
        "It holds the fleet's private inventory (host names, ids, addresses, secret\n"
        "labels) that must never ship in a public package. Copy private_rules.example.py\n"
        "to private_rules.py and fill it in. Refusing to build without it.")



# Anything matching one of these in a --public package is a build failure, not a
# warning. The 26-char rule catches Mattermost ids; the key shapes catch leaked
# credentials in any doc that quotes one.



def version():
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', (ROOT / "tinycmdr.py").read_text(
        encoding="utf-8", errors="replace"), re.M)
    return m.group(1) if m else "unknown"


def host_values():
    """Values that exist only on THIS host. A package containing any of them is
    leaking this machine's identity, channels or secrets — refuse to build."""
    vals = {}
    cfg_path = ROOT / "config.json"
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
        for section, key, label in (
                ("mattermost", "url", "mattermost url"),
                ("mattermost", "token", "mattermost token"),
                ("llm", "base_url", "llm base url")):
            v = ((cfg.get(section) or {}).get(key) or "")
            if isinstance(v, str) and len(v) >= 6:
                vals[label] = v
        for u in ((cfg.get("mattermost") or {}).get("allowed_users") or []):
            if isinstance(u, str) and len(u) >= 6:
                vals["allowed user id"] = u
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                if v.strip() and len(v.strip()) >= 8:
                    vals[f"env {k.strip()}"] = v.strip()
    return vals


def write_fleet_secrets(target):
    """install/fleet-secrets.env with the fleet-wide keys, taken from this box's .env
    so they are never typed again. Read by install-tinycmdr.ps1 automatically."""
    env_path = ROOT / ".env"
    vals = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() in FLEET_WIDE_KEYS and v.strip():
                vals[k.strip()] = v.strip()
    if not vals:
        return {}
    lines = ["# fleet-wide keys (same on every host). install-tinycmdr.ps1 reads this",
             "# file automatically and writes these into the install's .env.",
             "# Per-bot keys are NOT here: Mattermost token and DeepSeek key are per host."]
    lines += [f"{k}={vals[k]}" for k in FLEET_WIDE_KEYS if k in vals]
    p = target / SECRETS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return vals


def write_fleet_defaults(target):
    cfg_path = ROOT / "config.json"
    cfg = {}
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    mm, llm = cfg.get("mattermost") or {}, cfg.get("llm") or {}
    users = [u for u in (mm.get("allowed_users") or []) if isinstance(u, str) and u]
    out = {
        "_readme": [
            "Fleet defaults for install-tinycmdr.ps1: with this file present a host",
            "installs with no arguments and nothing hand-edited. It carries no",
            "secrets - the Mattermost bot token is written to .env at install time.",
            "Command-line switches always win over these values.",
        ],
        "mattermost_url": mm.get("url") or "",
        "mattermost_port": mm.get("port") or 443,
        "allowed_user": users[0] if users else "",
        "model_base_url": llm.get("base_url") or "",
        "model": llm.get("model") or "main",
        # A fleet host keeps the layout and the boot-start task it has always run.
        # The PUBLIC package ships no fleet-defaults.json at all, so a reader gets
        # the profile default (%USERPROFILE%\tinycmdr) and the logon autostart
        # that needs no administrator rights.
        "install_dir": "C:\\tinycmdr",
        "as_service": True,
    }
    p = target / FLEET_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def lf_only(path):
    """A .sh with CRLF endings is not runnable: bash reads the shebang as
    "#!/usr/bin/env bash\r" and dies with "syntax error near '$\'in\r\''".
    The Windows working tree can carry CRLF even though the shipped kit must be
    LF, so normalise here instead of trusting the checkout.

    A SHELL SCRIPT IS NOT ALWAYS NAMED *.sh. The extensionless `tinycmdr` launcher
    is the file the PATH wrapper execs, and it shipped CRLF in every shape
    (measured 2026-09-26: a Mac read "tinycmdr: line 11: set: -^M: invalid option"
    the moment the verb resolved). Judge by the shebang, and leave the files that
    WANT their endings alone: tinycmdr.py is CRLF on purpose and carries bare CRs,
    and cmd.exe wants CRLF."""
    if path.suffix in (".py", ".cmd", ".bat", ".ps1"):
        return False
    raw = path.read_bytes()
    if b"\r\n" not in raw:
        return False
    if path.suffix not in (".sh", ".command") and not raw.startswith(b"#!"):
        return False
    path.write_bytes(raw.replace(b"\r\n", b"\n"))
    return True


def stage(target):
    """Copy the shipping set into target/, applying the exclusion rules."""
    target.mkdir(parents=True, exist_ok=True)
    for rel in SHIP:
        src = ROOT / rel
        if not src.exists():
            print(f"  ! missing {rel} — skipped")
            continue
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            for item in src.rglob("*"):
                if item.is_dir():
                    continue
                if any(part in FORBIDDEN_DIRS or part in FORBIDDEN_NAMES
                       for part in item.relative_to(src).parts):
                    continue
                if item.suffix in (".pyc", ".log", ".bak"):
                    continue
                # Rollback copies live beside the file they replace until a version is
                # proven; they must never ship (a stale test copy in the package is worse
                # than no test at all, because it passes). The suffix rules above missed
                # a backup named "x.py.bak-pre256-20260914-234923": its suffix is
                # ".bak-pre256-..." and the old name test looked for ".pre-" while the
                # real name had "-pre256-". One release shipped that file. So: match the
                # shape, not one spelling of it - ".bak" anywhere, "pre" followed by a
                # version digit, and the usual editor leftovers.
                if BACKUP_RE.search(item.name):
                    continue
                # Same rule for run output that is not a .log: jsonl run records and the
                # per-task artifact folders the eval runner leaves behind.
                if item.suffix == ".jsonl" or ".jsonl" in item.name:
                    continue
                if any(part.endswith("-artifacts") for part in item.relative_to(src).parts):
                    continue
                rel_from_src = item.relative_to(src).as_posix()
                if any(rel_from_src.startswith(host + "/") for host in HOST_SKILLS_SKIP):
                    continue
                out = dst / item.relative_to(src)
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, out)
                lf_only(out)
        else:
            shutil.copy2(src, dst)
            lf_only(dst)

    return target


TOOLS_STOCK = "tools-stock.sha256"


def _stock_history(rel):
    """sha256 of every committed version of one starter tool.

    tools/ is host-owned, so an update never overwrites it - but a copy that is still
    byte-for-byte a version the package shipped was never edited, and a fix in the
    package is that host's fix too. This lists every stock version, so the three
    updaters can tell "never touched" from "the agent's own file" without carrying a
    second copy. git is a convenience, never a requirement: a build from a tarball
    lists the version it is shipping.
    """
    seen = set()
    try:
        revs = subprocess.run(
            ["git", "-C", str(ROOT), "rev-list", "--all", "--", rel],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return seen
    if revs.returncode != 0:
        return seen
    for rev in revs.stdout.split():
        try:
            blob = subprocess.run(
                ["git", "-C", str(ROOT), "cat-file", "blob", "%s:%s" % (rev, rel)],
                capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if blob.returncode == 0:
            seen.add(hashlib.sha256(blob.stdout).hexdigest())
    return seen


def write_stock_manifest(stage_dir):
    """Write tools-stock.sha256: every stock version of every shipped starter tool.

    Called after redaction, so the current hashes are the bytes that actually ship.
    The file rides at the package root, NOT in tools/, because tools/ is host-owned
    and an update must copy the manifest itself.
    """
    rows = []
    for rel in sorted(r for r in SHIP if r.startswith("tools/")):
        src = stage_dir / rel
        if not src.is_file():
            continue
        hashes = _stock_history(rel)
        hashes.add(hashlib.sha256(src.read_bytes()).hexdigest())
        for h in sorted(hashes):
            rows.append("%s  %s" % (h, rel))
    (stage_dir / TOOLS_STOCK).write_text("\n".join(rows) + "\n",
                                         encoding="utf-8", newline="\n")
    return len(rows)


def verify_stock_manifest(stage_dir):
    """Problems with the written tools-stock.sha256; [] is the good answer.

    Every updater reads this file to tell a stock tools/ copy from the agent's own, so
    the manifest must (a) list the bytes it is shipping for every starter tool and
    (b) name only files the package ships. Both were ungraded: the file was written and
    never read back, so a manifest missing the current hash would keep every stock copy
    in place for ever, silently (audit 2026-12-06, 4.1d). The historical lines are
    deliberate - a host on any earlier stock version is still "never edited" - so the
    check is that the CURRENT hash is among them, not that every line matches the file.
    """
    problems = []
    try:
        text = (stage_dir / TOOLS_STOCK).read_text(encoding="utf-8")
    except OSError as e:
        return ["%s could not be read back (%s) - the updaters would leave every "
                "stock tool alone" % (TOOLS_STOCK, e)]
    listed = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            problems.append("%s has a malformed line: %r" % (TOOLS_STOCK, line))
            continue
        listed.setdefault(parts[1], set()).add(parts[0])
    shipped = sorted(r for r in SHIP if r.startswith("tools/"))
    for rel in shipped:
        src = stage_dir / rel
        if not src.is_file():
            continue
        want = hashlib.sha256(src.read_bytes()).hexdigest()
        if want not in listed.get(rel, set()):
            problems.append("%s does not list the shipped %s (the updaters would leave "
                            "every copy of it alone)" % (TOOLS_STOCK, rel))
    known = set(shipped)
    for rel in sorted(listed):
        if rel not in known:
            problems.append("%s lists %s, which the package does not ship"
                            % (TOOLS_STOCK, rel))
    return problems


# Secrets and personal ids get replaced rather than dropped: the docs stay
# useful on the new host, without carrying this box's credentials or ids.
PLACEHOLDER = {
    "mattermost token": "<mattermost-bot-token>",
    "allowed user id": "<your-mattermost-user-id>",
}


def sanitize(target, host_vals):
    """Replace secret values in the shipped files (never in APP_FILES, which must
    be clean by construction). Returns the list of redacted files."""
    changed = []
    for f in target.rglob("*"):
        if not f.is_file():
            continue
        rel = f.relative_to(target).as_posix()
        if rel in APP_FILES:
            continue
        if rel == SECRETS_FILE:
            # This file exists to carry the fleet-wide keys, so it must not go
            # through env-value redaction: doing so replaced every key with the
            # literal "<redacted: ANYSEARCH_API_KEY>" and both installers wrote that
            # into the new host's .env as if it were a key (seen 2026-09-11 on
            # the LAN model box and the Linux test box: search dead, HTTP 401 from the provider).
            # audit() and the zip verifier already exempt it the same way.
            continue
        # Bytes in, bytes out. A text-mode read applies universal newlines, so a CRLF file
        # comes back LF and the generator's stray `\r\r\n` insertions come back as an extra
        # blank line each (measured 2026-09-22: the shipped public build carried 84
        # extra blank lines and no longer matched the file the suites grade). A scrub must
        # change the strings it names and nothing else, newlines included.
        text = f.read_bytes().decode("utf-8", "surrogateescape")
        new = text
        for label, val in host_vals.items():
            if not val or val not in new:
                continue
            if rel == FLEET_FILE and label in FLEET_MAY_CARRY:
                # fleet-defaults.json exists to carry the fleet's own values; a
                # redacted allowed_user would leave the bot ignoring every DM
                continue
            if label in SECRET_LABELS:
                new = new.replace(val, PLACEHOLDER[label])
            elif label.startswith(ENV_PREFIX):
                new = new.replace(val, f"<redacted: {label[4:]}>")
        if new != text:
            f.write_bytes(new.encode("utf-8", "surrogateescape"))
            changed.append(rel)
    return changed


def audit(target, host_vals, allow_secrets=False):
    """Fail on secrets and on any host value inside shippable code; merely warn
    about this fleet's hostnames appearing in skills, which are documentation
    about the fleet and are meant to be useful as-is."""
    problems, warnings, scanned = [], [], 0
    for f in target.rglob("*"):
        if not f.is_file():
            continue
        scanned += 1
        rel = f.relative_to(target).as_posix()
        parts = f.relative_to(target).parts
        if f.name in FORBIDDEN_NAMES or any(p in FORBIDDEN_DIRS for p in parts):
            # tools/ is per-host payload - except the starter files SHIP
            # names explicitly, which are shipped source like soul.example.md.
            if rel not in {r for r in SHIP if r.startswith("tools/")}:
                problems.append(f"forbidden file: {rel}")
        if parts[0] == "maintenance" and f.name not in ALLOWED_MAINTENANCE:
            problems.append(f"host-specific maintenance script: {rel}")
        # Windows PowerShell 5.1 decodes a BOM-less file as ANSI, so a UTF-8 em
        # dash inside a string turns into a smart quote and breaks the parse.
        # Shipped scripts must be pure ASCII.
        # A BOM breaks JSON parsing and HTTP header values, and a token the
        # installer wrote with one in .env is a silent 401. Notepad and
        # PowerShell 5.1 both add one, so gate it.
        if f.suffix.lower() in (".json", ".example") or f.name == ".env.example":
            if f.read_bytes()[:3] == b"\xef\xbb\xbf":
                problems.append(f"UTF-8 BOM in a shipped data file: {rel}")
        # The .sh half of this gate covers the scripts THIS package runs on a new
        # host (installer, launcher, restart helper) - the ones that must parse in
        # any locale. Skill scripts are the agent's own toolkit and ship as-is,
        # like the .py and .md beside them.
        runs_here = (rel.startswith("install/") or rel.startswith("maintenance/")
                     or rel == "launch-tinycmdr.sh")
        if f.suffix.lower() in (".ps1", ".bat", ".vbs", ".cmd") or (
                f.suffix.lower() == ".sh" and runs_here):
            raw = f.read_bytes()
            nonascii = [b for b_ in [raw] for b in b_ if b > 127]
            if nonascii:
                problems.append(
                    f"non-ASCII bytes in a script (PS 5.1 will misparse it): {rel}")
        text = f.read_text(encoding="utf-8", errors="replace")
        for label, val in host_vals.items():
            if not val or val not in text:
                continue
            if label.startswith(ENV_PREFIX):
                if rel == SECRETS_FILE and allow_secrets:
                    continue          # this file exists to carry the fleet keys
                problems.append(f"secret {label} in {rel}")
                continue
            if rel == FLEET_FILE and label in FLEET_MAY_CARRY:
                continue          # fleet-defaults.json exists to carry these
            hard = (label in SECRET_LABELS or rel in APP_FILES)
            (problems if hard else warnings).append(f"{label} in {rel}")
    return problems, warnings, scanned


def prune(stage_dir, prefixes):
    """Drop whole subtrees (skills this fleet's docs live in). Returns the count."""
    dropped = 0
    for pre in prefixes:
        target = stage_dir / pre
        if target.is_dir():
            dropped += len([f for f in target.rglob("*") if f.is_file()])
            shutil.rmtree(target)
    return dropped


def redact_public(stage_dir):
    """Scrub personal strings out of every non-code file. Returns {file: n_hits}."""
    changed = {}
    for f in sorted(stage_dir.rglob("*")):
        if not f.is_file() or f.suffix.lower() in (".png", ".gz", ".zip"):
            continue
        rel = f.relative_to(stage_dir).as_posix()
        if rel in APP_FILES and rel not in PUBLIC_REDACT_DOCS:
            # the app itself must be byte-identical to the live file, so a hit
            # here is a bug in tinycmdr.py, not something to silently rewrite
            continue
        text = f.read_bytes().decode("utf-8", "surrogateescape")   # bytes in, bytes out
        new, n = text, 0
        for pat, repl in PUBLIC_RULES:
            new, k = re.subn(pat, repl, new)
            n += k
        if n:
            f.write_bytes(new.encode("utf-8", "surrogateescape"))
            changed[rel] = n
    return changed


def audit_public(stage_dir):
    """Any personal string left anywhere (code included) fails the build."""
    problems = []
    for f in sorted(stage_dir.rglob("*")):
        if not f.is_file() or f.suffix.lower() in (".png", ".gz", ".zip"):
            continue
        rel = f.relative_to(stage_dir).as_posix()
        text = f.read_text(encoding="utf-8", errors="replace")
        for pat in PUBLIC_FORBIDDEN:
            for m in set(re.findall(pat, text)):
                problems.append(f"private string {m!r} ({pat}) in {rel}")
    return problems


# The package states Python 3.10 as its floor in the README and requirements, so a shipped
# .py that only PARSES on a newer interpreter is a broken promise: 2.3.0 went out with two
# suites using a nested same-quote f-string (3.12-only, PEP 701), found by unpacking the
# published archive on a 3.10 host. Parse every shipped .py against the floor, not the
# interpreter this build happens to run on.
PY_FLOOR = (3, 10)


def maintenance_drift():
    """Problems where SHIP's maintenance/ entries disagree with ALLOWED_MAINTENANCE.

    SHIP never listed it, so the macOS package shipped without the file the installer
    prints as its day-two command and install/README-macos.md §5 documents - while the
    installer's copy loop said nothing about the miss. `audit()` only rejects files that
    are PAST ALLOWED_MAINTENANCE, so a permitted-but-absent file was invisible. The two
    lists are now asserted equal, in both directions.
    """
    shipped = {rel.split("/", 1)[1] for rel in SHIP if rel.startswith("maintenance/")}
    allowed = set(ALLOWED_MAINTENANCE)
    problems = []
    for name in sorted(allowed - shipped):
        problems.append(f"SHIP omits maintenance/{name}, which ALLOWED_MAINTENANCE permits "
                        f"(the package would not carry a file an install is told to run)")
    for name in sorted(shipped - allowed):
        problems.append(f"SHIP lists maintenance/{name}, which ALLOWED_MAINTENANCE does not "
                        f"permit (audit() would refuse this build)")
    return problems


def platform_drift():
    """Problems with the per-container platform lists (PLATFORM_FILES).

    Both ways the list rots are silent, so both are refused at build time: a name SHIP
    does not carry makes the skip a no-op (the file rides in all three containers), and a
    name two platforms claim is skipped from BOTH containers' kits even though one of them
    owns it. The hand-kept list is the deliberate cost; see PLATFORM_FILES.
    """
    problems = []
    known = set(SHIP)
    seen = {}
    for plat in sorted(PLATFORM_FILES):
        for rel in PLATFORM_FILES[plat]:
            if rel not in known:
                problems.append(f"PLATFORM_FILES[{plat}] names {rel}, which SHIP does not "
                                f"list - the skip would be a no-op and it would ship in "
                                f"every container")
            if rel in seen and seen[rel] != plat:
                problems.append(f"{rel} is platform-native for both {seen[rel]} and {plat} "
                                f"- each container would drop it as foreign")
            seen.setdefault(rel, plat)
    return problems


def tier_drift():
    """Problems where config.example.json disagrees with DEFAULT_CONFIG's safety tiers.

    config.example.json, and the example was missing the `robocopy /MOVE` confirm pattern
    that DEFAULT_CONFIG and that release's own changelog both carry (8 vs 9) - so a fresh
    install shipped without the gate the changelog announced. Nothing caught it: the suites
    run against tests/fixture-config.json, which holds ZERO confirm and content patterns, so
    "all suites green" says nothing about the file the installers copy. The safety tiers must
    match the code exactly; the other keys are the reader-facing template and may differ.
    """
    import socket as _socket
    problems = []
    src = (ROOT / "tinycmdr.py").read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(src)
    node = next((n for n in tree.body if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "DEFAULT_CONFIG" for t in n.targets)), None)
    if node is None:
        return ["tinycmdr.py: DEFAULT_CONFIG not found, cannot check config.example.json"]
    ns = {"socket": _socket, "os": __import__("os"), "platform": __import__("platform")}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<default-config>", "exec"), ns)
    code = ns["DEFAULT_CONFIG"]["agent"]
    example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))["agent"]
    for key in ("blocked_patterns", "confirm_patterns", "confirm_content_patterns"):
        want = [str(x) for x in (code.get(key) or [])]
        have = [str(x) for x in (example.get(key) or [])]
        for pat in want:
            if pat not in have:
                problems.append(
                    f"config.example.json: {key} is missing {pat!r} (DEFAULT_CONFIG has it, "
                    f"and every installer copies this file)")
        for pat in have:
            if pat not in want:
                problems.append(
                    f"config.example.json: {key} has {pat!r}, which DEFAULT_CONFIG does NOT "
                    f"(the two lists must agree)")
    return problems


def syntax_floor(folder):
    """Problems for any shipped .py that does not parse on the stated minimum."""
    problems, checked = [], 0
    for f in sorted(folder.rglob("*.py")):
        rel = f.relative_to(folder).as_posix()
        try:
            ast.parse(f.read_text(encoding="utf-8", errors="replace"),
                      filename=rel, feature_version=PY_FLOOR)
            checked += 1
        except SyntaxError as e:
            problems.append(f"{rel}:{e.lineno} does not parse on Python "
                            f"{PY_FLOOR[0]}.{PY_FLOOR[1]} ({e.msg})")
    print(f"syntax floor: {checked} .py file(s) parse on Python "
          f"{PY_FLOOR[0]}.{PY_FLOOR[1]}")
    return problems


_CMD_BARE_PAREN_RX = re.compile(r"(?<!\^)[()]")
_CMD_QUOTED_RX = re.compile(r'"[^"]*"')


def cmd_block_parens(folder):
    """Problems for a shipped .cmd whose TEXT inside a ( ... ) block carries a bare
    parenthesis.

    cmd.exe scans a whole ( ... ) block before it evaluates the condition, so one
    unescaped parenthesis in the text of any line inside it ends the block early and
    the file dies with ". was unexpected at this time." - exit 255, no other message -
    whether or not that branch would ever run. The v1.0.94 uninstall door shipped
    exactly that: two echo lines in its "does not look like a tinycmdr install" block,
    so a double-click flashed one cryptic line and closed, on every machine (operator
    report, measured on Windows 10 2026-10-09; the shim carries the same class,
    measured 2026-09-29). Escape the pair as ^( ... ^).

    Structure the scan ignores: the "(" that ends a line and the leading ")" - or
    ") else (" - that closes a block, parens inside "double quotes" (cmd does not read
    those as structure; the shim's quoted PowerShell one-liner depends on it), ^( / ^)
    escapes, and the `echo(` empty-line idiom. A one-line `if x (echo y)` block or a
    nested for-in set inside a block would be flagged; no shipped door uses either,
    and the refusal names the line so the author can look.
    """
    problems = []
    files = sorted(folder.rglob("*.cmd")) + sorted(folder.rglob("*.bat"))
    for f in files:
        rel = f.relative_to(folder).as_posix()
        depth = 0
        for n, line in enumerate(
                f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            s = _CMD_QUOTED_RX.sub('""', line).strip()
            if not s:
                continue
            while s.startswith(")") and not s.startswith("^)"):
                depth -= 1
                s = s[1:].lstrip()
            body, opens = s.rstrip(), 0
            if body.endswith("(") and not body.endswith("^("):
                opens, body = 1, body[:-1].rstrip()
            if depth > 0:
                body = re.sub(r"(?i)\becho\(", "echo", body)
                hit = _CMD_BARE_PAREN_RX.search(body)
                if hit:
                    problems.append(
                        f"{rel}:{n}: a bare '{hit.group(0)}' in a line inside a cmd "
                        f"( ... ) block - cmd reads it as the END of the block before "
                        f"the branch would even run; escape it as ^{hit.group(0)}")
            depth += opens
    print(f"cmd blocks: {len(files)} script(s) free of bare parens inside blocks")
    return problems


def payload_floor():
    """What ONE turn of this build rents before any history: the system prompt
    plus the visible tool schemas, measured with the shipped fixture config
    (no skills, no custom tools) so the number compares between builds and boxes.
    Payload growth is visible per cut."""
    import hashlib
    import importlib.util
    with tempfile.TemporaryDirectory(prefix="tinycmdr-probe-") as tmp:
        tmp = pathlib.Path(tmp)
        shutil.copy2(ROOT / "tinycmdr.py", tmp / "tinycmdr.py")
        shutil.copy2(ROOT / "tests" / "fixture-config.json", tmp / "config.json")
        spec = importlib.util.spec_from_file_location("tinycmdr_probe",
                                                  tmp / "tinycmdr.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["tinycmdr_probe"] = mod
        spec.loader.exec_module(mod)
        prompt = mod.build_system_prompt()
        schemas = json.dumps(mod.select_tool_schemas(None))
        tok = mod.est_tokens(prompt + schemas)
        # the build's RotatingFileHandler holds tinycmdr.log open in the probe
        # dir; release it or Windows refuses to delete the directory after
        mod._log_listener.stop()
        for _h in mod._log_listener.handlers:
            _h.close()
    digest = hashlib.sha256((ROOT / "tinycmdr.py").read_bytes()).hexdigest()[:16]
    return len(prompt), len(schemas), tok, digest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true", help="show what would ship")
    ap.add_argument("--public", action="store_true",
                    help="blog/release build: no fleet defaults, no keys, private "
                         "runbooks dropped, everything else redacted, and a scan that "
                         "REFUSES the build on any surviving personal string")
    ap.add_argument("--no-fleet", action="store_true",
                    help="omit fleet-defaults.json (a generic, argument-driven package)")
    ap.add_argument("--macos", action="store_true",
                    help="also build dist/tinycmdr-<v>-macos.zip (macOS kit: the same\n                         staged tree plus the launchd installer)")
    ap.add_argument("--no-secrets", action="store_true",
                    help="omit install/fleet-secrets.env (no keys in the package; hosts "
                         "then need -SecretsFile)")
    args = ap.parse_args()

    public = args.public
    if public:
        args.no_fleet = True
        args.no_secrets = True

    ver = version()
    host_vals = host_values()
    print(f"tinycmdr package builder — version {ver}"
          + ("  [PUBLIC RELEASE]" if public else ""))
    print(f"host-specific values that must NOT appear: {len(host_vals)}")
    for label in host_vals:
        print(f"  will check: {label}")

    try:
        p_ch, s_ch, tok, digest = payload_floor()
        print(f"payload floor: prompt {p_ch:,} ch + schemas {s_ch:,} ch "
              f"= {p_ch + s_ch:,} (~{tok:,} est-tok) · build {digest}")
    except Exception as exc:
        print(f"payload floor: PROBE FAILED ({exc})")

    with tempfile.TemporaryDirectory(prefix="tinycmdr-pkg-") as tmp:
        stage_dir = pathlib.Path(tmp) / f"tinycmdr-{ver}"
        stage(stage_dir)
        if public:
            n = prune(stage_dir, PUBLIC_PRUNE)
            print(f"\npublic: dropped {n} file(s) under "
                  f"{', '.join(PUBLIC_PRUNE)} (skills are the operator's to bring)")
            sk = stage_dir / "skills"
            sk.mkdir(parents=True, exist_ok=True)
            for srel in SHIPPED_SKILLS:
                ssrc = ROOT / srel
                if ssrc.is_file():
                    sdst = stage_dir / srel
                    sdst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(ssrc, sdst)
                    lf_only(sdst)
            (sk / "README.md").write_text(PUBLIC_SKILLS_README, encoding="utf-8",
                                          newline="\n")
            print("public: wrote skills/README.md and kept %d starter skill(s)"
                  % len(SHIPPED_SKILLS))
        if not args.no_fleet:
            fleet = write_fleet_defaults(stage_dir)
            print(f"fleet defaults: {fleet['mattermost_url']} | {fleet['model_base_url']} "
                  f"| allowed_user={'set' if fleet['allowed_user'] else 'unset'}")
        secrets_written = {}
        if not args.no_secrets:
            secrets_written = write_fleet_secrets(stage_dir)
            if secrets_written:
                print("fleet secrets : " + ", ".join(sorted(secrets_written))
                      + "  <-- the package now carries these keys; keep the zip to "
                        "your own hosts")

        if args.list:
            print("\nwould ship:")
            for f in sorted(stage_dir.rglob("*")):
                if f.is_file():
                    print(f"  {f.relative_to(stage_dir)}  ({f.stat().st_size} B)")
            return 0

        redacted = sanitize(stage_dir, host_vals)
        if redacted:
            print(f"\nredacted {len(redacted)} file(s) that carried secrets/ids:")
            for r_ in redacted:
                print(f"  ~ {r_}")
        if public:
            scrubbed = redact_public(stage_dir)
            if scrubbed:
                print(f"\npublic: scrubbed personal strings out of {len(scrubbed)} "
                      f"file(s) ({sum(scrubbed.values())} replacements):")
                for r_ in sorted(scrubbed):
                    print(f"  ~ {r_}  ({scrubbed[r_]})")
        problems, warnings, scanned = audit(stage_dir, host_vals,
                                            allow_secrets=not args.no_secrets)
        if public:
            problems += audit_public(stage_dir)
        problems += syntax_floor(stage_dir)
        problems += cmd_block_parens(stage_dir)
        problems += tier_drift()
        problems += maintenance_drift()
        problems += platform_drift()
        if problems:
            print("\nBUILD REFUSED — the package would carry secrets or host data:")
            for p in problems:
                print(f"  ! {p}")
            return 2
        print(f"\naudit: {scanned} files, no forbidden names, no secrets, "
              f"no host values in shipped code")
        if public:
            print("public scan: no personal strings anywhere (domains, hosts, "
                  "ids, names, paths, keys)")
        if warnings and not public:
            files = sorted({w.split(" in ", 1)[1] for w in warnings})
            print(f"note: {len(files)} skill file(s) mention this fleet's "
                  f"hostnames (documentation, shipped as-is):")
            for f in files[:8]:
                print(f"  - {f}")
            if len(files) > 8:
                print(f"  ... and {len(files) - 8} more")

        # The starter tools are host-owned, so a fixed default reached only new installs
        # until the updaters learned to tell stock bytes from the agent's own. The
        # manifest is written last: its current hashes are the bytes that ship - and it
        # is read back here, because nothing else grades it and a manifest that misses
        # the bytes it ships silently stops every refresh (audit 2026-12-06, 4.1d).
        n_stock = write_stock_manifest(stage_dir)
        stock_problems = verify_stock_manifest(stage_dir)
        if stock_problems:
            print("\nBUILD REFUSED - the stock-tool manifest does not match the package:")
            for p in stock_problems:
                print(f"  ! {p}")
            return 2
        print(f"stock tools: {n_stock} version hash(es) for the updaters, every shipped "
              f"starter tool's current bytes among them")

        # These hashes are PRINTED as a build receipt, next to the one manifest the
        # updaters DO read (tools-stock.sha256, above).
        files = sorted(f for f in stage_dir.rglob("*") if f.is_file())
        print("  sha256 of the files that matter:")
        for rel in ("tinycmdr.py", "config.example.json", ".env.example",
                    "INSTALL-WINDOWS.cmd",
                    "install/install-tinycmdr.ps1", "install/install-tinycmdr.cmd",
                    "install/install-tinycmdr.sh",
                    "install/install-tinycmdr-macos.sh",
                    "install/com.tinycmdr.agent.plist"):
            p = stage_dir / rel
            if p.exists():
                print("    %s  %s" % (hashlib.sha256(p.read_bytes()).hexdigest()[:16], rel))
        print("  %d files in the package" % len(files))

        DIST.mkdir(exist_ok=True)
        suffix = "" if public else "-fleet"
        zip_path = DIST / f"tinycmdr-{ver}-win{suffix}.zip"
        win_skip = platform_skip("win")
        write_zip(stage_dir, zip_path, skip=win_skip)

        # verify the zip itself, not just the staging dir
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            bad = [n for n in names
                   if pathlib.PurePosixPath(n).name in FORBIDDEN_NAMES]
            # The prune is graded on the ARTIFACT, not on the list: a container that
            # still carries another platform's door is refused like a leak.
            wforeign = sorted(rel for rel in (n.split("/", 1)[1] for n in names
                                              if "/" in n) if rel in win_skip)
            leak, soft = [], []
            for n in names:
                if n.endswith("/"):
                    continue
                rel = n.split("/", 1)[1] if "/" in n else n
                blob = z.read(n).decode("utf-8", errors="replace")
                for label, val in host_vals.items():
                    if not val or val not in blob:
                        continue
                    if label.startswith(ENV_PREFIX):
                        if rel == SECRETS_FILE and not args.no_secrets:
                            continue
                        leak.append(f"secret {label} in {rel}")
                        continue
                    if rel == FLEET_FILE and label in FLEET_MAY_CARRY:
                        continue
                    hard = (label in SECRET_LABELS or rel in APP_FILES)
                    (leak if hard else soft).append(f"{label} in {rel}")
            inner = hashlib.sha256(z.read(f"tinycmdr-{ver}/tinycmdr.py")).hexdigest()
            # The installer's scheduled task runs the supervisor. A package without it
            # installs a host whose task points at a missing file, so the package is
            # refused here rather than shipping a dead watchdog.
            guarded = [n for n in names if n.endswith("/tinycmdr-supervise.py")]
            zlaunch = next(((z.getinfo(n).external_attr >> 16) & 0o777 for n in names
                            if n.endswith("/tinycmdr")), 0)

        live_inner = hashlib.sha256((ROOT / "tinycmdr.py").read_bytes()).hexdigest()
        ok = (not bad and not leak and not wforeign and inner == live_inner
              and bool(guarded) and bool(zlaunch & 0o111))
        print(f"\nzip: {zip_path}")
        print(f"  {len(names)} entries, {zip_path.stat().st_size / 1024:.0f} KB")
        print(f"  tinycmdr.py in zip matches the live file: {inner == live_inner}")
        print(f"  the watchdog rides in the package: {bool(guarded)}")
        print(f"  the launcher itself (what the shim execs): {oct(zlaunch)} "
              f"(executable: {bool(zlaunch & 0o111)})")
        print(f"  no forbidden filenames: {not bad}")
        print(f"  no other platforms' doors: {not wforeign}")
        print(f"  no secrets/ids anywhere: {not leak}")
        print(f"  fleet hostnames in skills (informational): {len(soft)}")
        for f in wforeign:
            print(f"    ! {f}")
        if leak:
            for l in leak:
                print(f"    ! {l}")

        # The same staged tree as a tarball: the .sh half of the kit needs its
        # exec bits, which a zip does not carry dependably - and on Windows the
        # filesystem has no exec bit at all, so set the modes explicitly rather
        # than trusting st_mode.
        tar_path = DIST / f"tinycmdr-{ver}-linux{suffix}.tar.gz"
        linux_skip = platform_skip("linux")

        def _modes(ti):
            rel = ti.name.split("/", 1)[1] if "/" in ti.name else ""
            if rel in linux_skip:
                return None                          # tarfile drops the member
            if ti.isdir():
                ti.mode = 0o755
            elif wants_exec_bit(ti.name):
                ti.mode = 0o755
            else:
                ti.mode = 0o644
            return ti

        with tarfile.open(tar_path, "w:gz") as t:
            t.add(stage_dir, arcname=stage_dir.name, filter=_modes)
        with tarfile.open(tar_path) as t:
            tfiles = [m for m in t.getmembers() if m.isfile()]
            tbad = [m.name for m in tfiles
                    if pathlib.PurePosixPath(m.name).name in FORBIDDEN_NAMES
                    or BACKUP_RE.search(pathlib.PurePosixPath(m.name).name)]
            tforeign = sorted(rel for rel in (m.name.split("/", 1)[1] for m in tfiles
                                              if "/" in m.name) if rel in linux_skip)
            tinner = hashlib.sha256(
                t.extractfile(f"{stage_dir.name}/tinycmdr.py").read()).hexdigest()
            tmode = next((m.mode for m in tfiles
                          if m.name.endswith("install/install-tinycmdr.sh")), 0)
            tlaunch = next((m.mode for m in tfiles
                            if m.name.endswith("/tinycmdr")), 0)
        tar_ok = (not tbad and not tforeign and tinner == live_inner and tmode & 0o111
                  and tlaunch & 0o111)
        print(f"\ntarball: {tar_path}")
        print(f"  {len(tfiles)} files, {tar_path.stat().st_size / 1024:.0f} KB")
        print(f"  tinycmdr.py matches the live file: {tinner == live_inner}")
        print(f"  install-tinycmdr.sh mode: {oct(tmode)} (executable: {bool(tmode & 0o111)})")
        print(f"  the launcher itself (what the shim execs): {oct(tlaunch)} "
              f"(executable: {bool(tlaunch & 0o111)})")
        print(f"  no forbidden filenames: {not tbad}")
        print(f"  no other platforms' doors: {not tforeign}")
        for f in tforeign:
            print(f"    ! {f}")
        # macOS: the same staged tree as a zip (Finder extracts it), with the exec bits
        # written explicitly because the build host has no exec bit to copy. The launchd
        # Every file the INSTALLER requires must be in the package. Dropping `tests` from the
        # download made every install die with "package is missing tests (run the installer from
        # the extracted zip)": the copy lists tolerate a missing file, this list does not, and
        # -VerifyOnly never reaches it. Parse the list and fail the build instead.
        inst = stage_dir / "install" / "install-tinycmdr.ps1"
        if inst.exists():
            m = re.search(r"\$required\s*=\s*@\(([^)]*)\)",
                          inst.read_text(encoding="utf-8", errors="replace"))
            if not m:
                raise SystemExit("cannot read the installer's $required list: it guards every "
                                 "install, so a build without it proves nothing")
            need = re.findall(r'"([^"]+)"', m.group(1))
            # Against the WIN container, not the staged tree: the zip is written with
            # skip=platform_skip("win"), so a required name that only exists in the
            # staged tree proves nothing for the download a user gets - a file that is
            # both required and pruned passed the build and reached users as "package
            # is missing X" at install time (the class of their own tests-dropped
            # incident; measured 2026-10-10).
            win_skip = platform_skip("win")
            miss = [n for n in need
                    if n in win_skip or not (stage_dir / n).exists()]
            if miss:
                raise SystemExit("the installer requires file(s) the package does not carry: %s"
                                 % ", ".join(miss))
            print("  installer's required files all present: %d" % len(need))

        # plist is parsed here rather than trusted: launchd refusing a plist is the kind of
        # failure nobody sees until the install is already "done".
        mac_ok = True
        if args.macos:
            mac_path = DIST / f"tinycmdr-{ver}-macos{suffix}.zip"
            mac_skip = platform_skip("macos")
            write_zip(stage_dir, mac_path, skip=mac_skip)
            with zipfile.ZipFile(mac_path) as z:
                mac_names = z.namelist()
                macbad = [n for n in mac_names
                          if pathlib.PurePosixPath(n).name in FORBIDDEN_NAMES]
                macforeign = sorted(rel for rel in (n.split("/", 1)[1] for n in mac_names
                                                    if "/" in n) if rel in mac_skip)
                macinner = hashlib.sha256(z.read(f"tinycmdr-{ver}/tinycmdr.py")).hexdigest()
                rendered = (z.read(f"tinycmdr-{ver}/install/com.tinycmdr.agent.plist")
                            .decode("utf-8")
                            .replace("__LABEL__", "com.example.test")
                            .replace("__PYTHON__", "/tmp/venv/bin/python")
                            .replace("__APP__", "/tmp/tinycmdr"))
                try:
                    pl = plistlib.loads(rendered.encode("utf-8"))
                    plist_ok = (pl.get("Label") == "com.example.test"
                                and pl.get("RunAtLoad") is True
                                and isinstance(pl.get("KeepAlive"), dict)
                                and pl["KeepAlive"].get("SuccessfulExit") is False
                                and len(pl.get("ProgramArguments", [])) == 2)
                except Exception as e:                      # noqa: BLE001
                    plist_ok = False
                    print(f"    ! plist did not parse: {e}")
                inst = f"tinycmdr-{ver}/install/install-tinycmdr-macos.sh"
                macmode = (z.getinfo(inst).external_attr >> 16) & 0o777
                maclaunch = (z.getinfo(f"tinycmdr-{ver}/tinycmdr")
                             .external_attr >> 16) & 0o777
                mleak, msoft = [], []
                for n in mac_names:
                    if n.endswith("/"):
                        continue
                    rel = n.split("/", 1)[1] if "/" in n else n
                    blob = z.read(n).decode("utf-8", errors="replace")
                    for label, val in host_vals.items():
                        if not val or val not in blob:
                            continue
                        if label.startswith(ENV_PREFIX) and rel == SECRETS_FILE:
                            continue
                        if rel == FLEET_FILE and label in FLEET_MAY_CARRY:
                            continue
                        # Same rule as the Windows zip: a host value in shipped CODE (or
                        # a secret anywhere) fails the build; a host value in skills is
                        # documentation about this fleet and ships as-is.
                        hard = (label in SECRET_LABELS or rel in APP_FILES)
                        (mleak if hard else msoft).append(f"{label} in {rel}")
            mac_ok = (not macbad and not macforeign and not mleak
                      and macinner == live_inner and plist_ok
                      and bool(macmode & 0o111) and bool(maclaunch & 0o111))
            print(f"\nmacos zip: {mac_path}")
            print(f"  {len(mac_names)} entries, {mac_path.stat().st_size / 1024:.0f} KB")
            print(f"  tinycmdr.py matches the live file: {macinner == live_inner}")
            print(f"  install-tinycmdr-macos.sh mode: {oct(macmode)} "
                  f"(executable: {bool(macmode & 0o111)})")
            print(f"  the launcher itself (what the shim execs): {oct(maclaunch)} "
                  f"(executable: {bool(maclaunch & 0o111)})")
            print(f"  launchd plist parses and is complete: {plist_ok}")
            print(f"  no forbidden filenames: {not macbad}")
            print(f"  no other platforms' doors: {not macforeign}")
            print(f"  no secrets/ids anywhere: {not mleak}")
            print(f"  fleet hostnames in skills (informational): {len(msoft)}")
            for f in macforeign:
                print(f"    ! {f}")
            for l in mleak:
                print(f"    ! {l}")

        return 0 if (ok and tar_ok and mac_ok) else 2


if __name__ == "__main__":
    sys.exit(main())
