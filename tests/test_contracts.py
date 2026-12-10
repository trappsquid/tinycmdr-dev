"""The must-agree contracts: each case DERIVES both sides, no hand lists.

Every page defect that reached a user today (2026-10-04) was one of these agreements
breaking silently: assets that never shipped, an id the test harness had not been told
about, an art URL the browser cached forever, a route table describing a file that no
longer existed, a shim branch swallowing a newer endpoint, an env var an installer wrote
that no code read. Each case below derives side A from one source and side B from
another, so adding something on one side without the other fails HERE - in the gate -
instead of on a fresh install.

The rule (docs/development.md 7): a reported bug lands as the fix PLUS the invariant
that grades its class. This file is where those invariants live; when a class has a
better home (test_webui_page's asset derivation, test_installer_unix's installed tree,
maintenance/check-package-assets.py for archives) it lives there and is not repeated.

    python tests/test_contracts.py
"""
import ast
import json
import re
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SRC = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
HARNESS = (BASE / "tests" / "webui_page_harness.js").read_text(encoding="utf-8")
CSS = (BASE / "assets" / "webui.css").read_text(encoding="utf-8")
DEV_DOC = (BASE / "docs" / "development.md").read_text(encoding="utf-8")
INSTALLERS = "\n".join(p.read_text(encoding="utf-8")
                       for p in sorted((BASE / "install").glob("install-tinycmdr*")))

FAILS = []


def check(what, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + what + ("" if ok else "  <- %s" % (detail,)))
    if not ok:
        FAILS.append(what)


def literal(name):
    """A module-level string literal (WEB_PAGE, WEB_THEME_CSS...) from tinycmdr.py."""
    for node in ast.walk(ast.parse(SRC)):
        if (isinstance(node, ast.Assign) and node.targets
                and getattr(node.targets[0], "id", "") == name
                and isinstance(node.value, ast.Constant)):
            return node.value.value
    raise SystemExit("no %s string literal in tinycmdr.py" % name)


def fn_source(name):
    for node in ast.walk(ast.parse(SRC)):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(SRC, node)
    raise SystemExit("no %s() in tinycmdr.py" % name)


def literal_from(path, name):
    """A module-level literal in ANOTHER tree file (build-package.py's PLATFORM_FILES,
    ...). Read from the source: build-package.py refuses to import without the private
    inventory, which a clone does not carry."""
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), str(path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    raise SystemExit("no %s in %s" % (name, path))


def main():
    page = literal("WEB_PAGE")

    # ---- 1. the ids the page looks up vs the ids the test harness fabricates --------
    # A missing id makes getElementById return null and the page dies on its next write;
    # the harness's IDS list is the stand-in DOM. Equality both ways: a page id the
    # harness lacks breaks the suite's realism, and a harness id the page never looks up
    # is dead weight.
    page_ids = set(re.findall(r"getElementById\('([a-z0-9-]+)'\)", page))
    m = re.search(r"const IDS = \[(.*?)\];", HARNESS, re.S)
    harness_ids = set(re.findall(r"'([a-z0-9-]+)'", m.group(1))) if m else set()
    check("every id the page looks up exists in the test harness's DOM",
          page_ids <= harness_ids, sorted(page_ids - harness_ids))
    # ...and every OTHER id the harness fabricates is one its own code touches (freshDom
    # writes emptymark's src from the markup, for instance): an id nobody uses is dead
    # weight, and "the page looks it up" is not the only legitimate reason to have it.
    harness_used = set(re.findall(r"byId\.([a-z0-9-]+)", HARNESS)) \
        | set(re.findall(r"byId\['([a-z0-9-]+)'\]", HARNESS))
    check("...and every other harness id is one the harness's own code touches",
          harness_ids <= page_ids | harness_used, sorted(harness_ids - page_ids - harness_used))

    # ---- 2. placeholders vs the substitutions that fill them -------------------------
    # A {{TOKEN}} with no replace passes straight to the browser as literal text - the
    # old raw-template class. The replace sets are read from the functions that serve.
    for surface, text, fn in ((  # (name, served text, the function that serves it)
            ("WEB_PAGE", page, "_web_page_html"),
            ("assets/webui.css", CSS, "_web_page_css"),
            ("the manifest", "", "_web_manifest"))):
        body = fn_source(fn)
        filled = set(re.findall(r'replace\("\{\{([A-Z_]+)\}\}"', body))
        if surface == "assets/webui.css":
            have = set(re.findall(r"\{\{([A-Z_]+)\}\}", text))
        elif surface == "the manifest":
            have = set(re.findall(r"\{\{([A-Z_]+)\}\}", body))
        else:
            have = set(re.findall(r"\{\{([A-Z_]+)\}\}", text))
        check("%s: every placeholder has a substitution" % surface,
              have <= filled, sorted(have - filled))

    # ---- 3. every asset the page references is a row in the docs route table ---------
    # The table said /colonnade.svg after the file was deleted; this is the class.
    refs = set()
    for u in re.findall(r'(?:src|href)="(/[^"?#]+)', page):
        refs.add(u)
    if "/chibi.png" in page or "EMPTY_ART" in page:
        refs.add("/chibi.png")
    for u in re.findall(r"url\((/[^)?]+)", CSS):
        refs.add(u)
    refs = {r for r in refs if not r.startswith("/api/")}
    pats = []
    for ln in DEV_DOC.splitlines():
        if not ln.startswith("| `"):
            continue
        cell = ln.split("|")[1]
        for part in cell.split(","):
            part = part.strip().strip("`").strip()
            if part.startswith("/"):
                pats.append(re.compile("^" + re.escape(part).replace(r"\*", "[^`]*") + "$"))
    missing = [r for r in sorted(refs) if not any(p.match(r) for p in pats)]
    check("every asset the page references is a row in development.md's route table",
          not missing, missing)

    # ---- 4. the installers' env names are names the code actually reads --------------
    # An installer writing TINYCMDR_X that no code reads is a silent no-op (or a typo'd
    # rename half-landed). Direction: installers -> code.
    code_env = set(re.findall(r"TINYCMDR_[A-Z0-9_]+", SRC))
    # The docs describe the whole product, so their names must exist in SOME program in
    # the tree (the app, the installers, the shim/updater, maintenance) - not necessarily
    # in tinycmdr.py: TINYCMDR_SERVICE is the installers', TINYCMDR_WHERE_ROLES where.py's.
    programs = [SRC, INSTALLERS,
                (BASE / "update.sh").read_text(encoding="utf-8"),
                (BASE / "tinycmdr").read_text(encoding="utf-8"),
                (BASE / "install.sh").read_text(encoding="utf-8")]
    programs += [q.read_text(encoding="utf-8")
                 for q in sorted((BASE / "maintenance").glob("*.py"))]
    # ...and the maintenance SHELL scripts, which read their own overrides: release.sh takes
    # TINYCMDR_SKIP_TREE_CHECK, TINYCMDR_SKIP_CI_GATE and TINYCMDR_SKIP_PRODUCT_CI, and
    # pre-push.sh drives the gates. Leaving them out made the docs unable to name an override
    # that really exists (measured 2026-10-08, writing §7 of docs/development.md).
    programs += [q.read_text(encoding="utf-8")
                 for q in sorted((BASE / "maintenance").glob("*.sh"))]
    docs_text = "\n".join(p.read_text(encoding="utf-8")
                          for p in sorted((BASE / "docs").glob("*.md"))) \
        + (BASE / "README.md").read_text(encoding="utf-8")
    docs_env = set(re.findall(r"TINYCMDR_[A-Z0-9_]+", docs_text))
    known = set(re.findall(r"TINYCMDR_[A-Z0-9_]+", "\n".join(programs)))
    check("every TINYCMDR_* the docs name exists in some program in the tree",
          docs_env <= known, sorted(docs_env - known))
    # ...and every key an installer writes into .env is one the code reads (a written
    # key nobody reads is a silent no-op). The Windows installer's writes are graded by
    # tests/test_installer_windows.py; this pinches the two POSIX installers.
    written = {"TINYCMDR_" + w
               for w in re.findall(r"printf 'TINYCMDR_([A-Z0-9_]+)=", INSTALLERS)}
    check("every TINYCMDR_* an installer writes into .env is one the code reads",
          written <= code_env, sorted(written - code_env))

    # ---- 4b. every RELATIVE link in the README resolves on an INSTALLED box ----------
    # README.md ships in the package; docs/, tests/, AGENTS.md and CHANGELOG.md do not. A
    # relative link into a folder the package does not carry is a 404 for the reader who
    # meets the README where it was installed (A-2026-10-11-01). Anything outside the
    # package is linked by its absolute URL instead, which works in both repositories and
    # on an installed box.
    _ship_src = (BASE / "maintenance" / "build-package.py").read_text(encoding="utf-8")
    _ship = set(ast.literal_eval(re.search(r"(?ms)^SHIP = (\[.*?\n\])",
                                           _ship_src).group(1)))
    _readme = (BASE / "README.md").read_text(encoding="utf-8")
    _bad_links = []
    for _m in re.finditer(r"\]\(([^)\s]+)", _readme):
        _target = _m.group(1).strip()
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", _target) or _target.startswith("#"):
            continue
        _path = _target.split("#", 1)[0].rstrip("/")
        if _path in _ship or any(s.startswith(_path + "/") for s in _ship):
            continue
        _bad_links.append(_target)
    check("every relative link in README.md points at something the package ships",
          not _bad_links, _bad_links)

    # The README's headline token figure was hand-written and had drifted: it said
    # ~4.1K while the clean build measured 4,624 est (2026-10-31). The pitch doc's
    # numbers are rendered and graded; this one is graded against the same clean
    # measurement now, so the next drift fails here instead of in a reader's inbox.
    _mp = subprocess.run(
        [sys.executable, str(BASE / "maintenance" / "measure-prompt.py"),
         "--tokenize", "", "--clean-only"],
        cwd=str(BASE), capture_output=True, text=True)
    _mm = re.search(r"^clean\s+v\S+\s+prompt.*=\s+([\d,]+)\s+est", _mp.stdout, re.M)
    _rm = re.search(r"~([\d.]+)K-token fixed prompt", _readme)
    if not _mm or not _rm:
        check("the README's fixed-prompt figure matches the clean measurement", False,
              "could not read both sides (rc=%s, out=%s)"
              % (_mp.returncode, (_mp.stdout or "")[-200:]))
    else:
        _est = int(_mm.group(1).replace(",", "")) / 1000.0
        _claim = float(_rm.group(1))
        check("the README's fixed-prompt figure matches the clean measurement",
              abs(_claim - _est) <= 0.4,
              f"README says ~{_claim}K, the clean build measures {_est:.2f}K est")
        _pm = re.search(r"^clean\s+v\S+\s+prompt\s+([\d,]+)\s+est", _mp.stdout, re.M)
        _am = re.search(r"every schema the registry holds:\s+\d+\s+\(([\d,]+)\s+est", _mp.stdout, re.M)
        _clean_prompt = int(_pm.group(1).replace(",", "")) if _pm else 0
        _clean_total = int(_mm.group(1).replace(",", "")) if _mm else 0
        _clean_all = int(_am.group(1).replace(",", "")) if _am else 0
        check("clean system-prompt prose stays within the 2,600-token ratchet",
              0 < _clean_prompt <= 2600,
              f"clean system prompt measured {_clean_prompt} est (ceiling 2,600)")
        check("clean fixed prompt (system + 13 core schemas) stays within the 5,000-token ratchet",
              0 < _clean_total <= 5000,
              f"clean fixed prompt measured {_clean_total} est (ceiling 5,000)")
        check("clean fixed prompt (all 21 core schemas) stays within the 6,300-token ratchet",
              0 < _clean_all <= 6300,
              f"clean all-21 prompt measured {_clean_all} est (ceiling 6,300)")

    # ---- 5. no route prefix shadows a later route (both routers) ---------------------
    # '/api/log' matched '/api/login' in the page harness because it was tested first -
    # the probe read as 200 and the token prompt bug stayed invisible. In a router, an
    # EARLIER prefix must never be a prefix of a LATER path.
    def shadows(prefixes):
        bad = []
        for i, a in enumerate(prefixes):
            for b in prefixes[i + 1:]:
                if a != b and b.startswith(a):
                    bad.append("%s before %s" % (a, b))
        return bad

    # Per HANDLER: do_GET and do_POST are separate dispatch chains, so a prefix only
    # shadows another in its own chain.
    chains, order = [], []
    for m in re.finditer(r'def (do_[A-Z]+)\(|self\.path\.startswith\("([^"]+)"\)', SRC):
        if m.group(1):
            chains.append((m.group(1), []))
        elif chains:
            chains[-1][1].append(m.group(2))
    bad = {"%s: %s" % (name, s) for name, pfx in chains for s in shadows(pfx)}
    order = sorted(bad)
    check("the server's route prefixes are ordered so none shadows a later one "
          "(each handler chain separately)", not bad, order[:4])
    shim_prefixes = re.findall(r"url\.indexOf\('([^']+)'\) === 0", HARNESS)
    check("the page harness's branches are ordered so none shadows a later one",
          not shadows(shim_prefixes), shadows(shim_prefixes))

    # ---- a starter tool ships in BOTH lists, or it ships nowhere -------------
    # `.gitignore` decides what git carries, SHIP/APP_FILES in build-package.py decide
    # what the archive contains and what the installers copy - the 1.0.68-1.0.70 assets
    # shipped in one hand list and not another, and a starter is the same shape of
    # promise. Both sides are derived, so a new starter cannot be forgotten in one of
    # them (tools/computer_use.py joined all three on 2026-10-05).
    _gi = (BASE / ".gitignore").read_text(encoding="utf-8")
    _tracked_tools = {"tools/%s" % t for t in re.findall(r"^!tools/(\S+)$", _gi, re.M)}
    _bp = (BASE / "maintenance" / "build-package.py").read_text(encoding="utf-8")
    _packed_tools = set(re.findall(r'"(tools/[^"/]+)"', _bp))
    check("every git-tracked tools/ file is in build-package's shipped lists",
          _tracked_tools and _tracked_tools <= _packed_tools,
          sorted(_tracked_tools - _packed_tools))
    check("...and build-package ships no tools/ file git does not track",
          _packed_tools <= _tracked_tools, sorted(_packed_tools - _tracked_tools))

    # ---- a helper ONE platform reads must not ride in another's package ---------------
    # The download is per platform, and every installer copies the package tree into the
    # install folder - so a file no reader on that host opens is clutter on its disk.
    # tinycmdr-supervise.py is the Windows scheduled task's respawner: the Windows kit
    # names it, the POSIX kit names it nowhere. PLATFORM_FILES in build-package.py is the
    # declaration that decides which containers carry it (platform_skip leaves it out of
    # the macOS and Linux archives); this pins the declaration to the readers.
    _pf = literal_from(BASE / "maintenance" / "build-package.py", "PLATFORM_FILES")
    _kits = {  # the files that RUN on the host, per platform: installers, updaters, doors
        "win": ("install/install-tinycmdr.ps1", "install/install-tinycmdr.cmd",
                "maintenance/restart-tinycmdr.ps1", "install.ps1", "update.ps1",
                "tinycmdr.cmd", "INSTALL-WINDOWS.cmd", "UNINSTALL-WINDOWS.cmd"),
        "posix": ("install/install-tinycmdr.sh", "install/install-tinycmdr-macos.sh",
                  "install/uninstall-tinycmdr-macos.sh",
                  "maintenance/restart-tinycmdr.sh",
                  "maintenance/restart-tinycmdr-macos.sh",
                  "install.sh", "update.sh"),
    }
    _kit_text = {k: "\n".join((BASE / r).read_text(encoding="utf-8") for r in files)
                 for k, files in _kits.items()}
    _watchdog = "tinycmdr-supervise.py"
    check("the Windows kit names the respawner",
          _watchdog in _kit_text["win"], "no reader in the Windows kit")
    check("the POSIX kit names it nowhere", _watchdog not in _kit_text["posix"],
          "a POSIX reader appeared; the file must not stay out of POSIX containers")
    check("...so PLATFORM_FILES declares it as the Windows container's file",
          _watchdog in _pf.get("win", ()), sorted(_pf))

    # ---- a release goes to the repo every installer and updater FETCHES from -------------
    # The source tree and the install surface are two repositories, and `gh` resolves one from
    # the tree it runs in - so an unflagged `gh release create` in the source repo publishes a
    # release nothing fetches from (measured 2026-10-07, the first cut after the split, before
    # release.sh named the repo). Side A is the repo release.sh publishes to; side B is the
    # repo the update path and the two installers download from. A new fetch path that names a
    # third repo fails here.
    _rel = (BASE / "maintenance" / "release.sh").read_text(encoding="utf-8")
    _m = re.search(r'RELEASE_REPO="\$\{TINYCMDR_RELEASE_REPO:-([^}"]+)\}"', _rel)
    _release_repo = _m.group(1) if _m else None
    _m = re.search(r'DEFAULT_UPDATE_URL = "https://github\.com/([^/"]+/[^/"]+)/', SRC)
    _update_repo = _m.group(1) if _m else None
    _fetch = {}
    _m = re.search(r'REPO="([^"]+)"', (BASE / "update.sh").read_text(encoding="utf-8"))
    _fetch["update.sh"] = _m.group(1) if _m else None
    _m = re.search(r'BASE="\$\{TINYCMDR_URL:-https://github\.com/([^/"]+/[^/"]+)/',
                   (BASE / "install.sh").read_text(encoding="utf-8"))
    _fetch["install.sh"] = _m.group(1) if _m else None
    check("release.sh names the repo a release is published to", bool(_release_repo),
          _release_repo)
    check("...and it is the repo the update path downloads from",
          bool(_update_repo) and _update_repo == _release_repo,
          "%s vs %s" % (_release_repo, _update_repo))
    check("...and the repo both installers download from",
          all(v == _release_repo for v in _fetch.values()),
          "%s vs %s" % (_release_repo, _fetch))

    # ---- the Windows tier is stated in ONE file, and it is complete ---------------------
    # tests/windows-tier.json is the single place this is declared: `must` and `scheduled`
    # partition what can run on Windows (the first is the platform-branch subset, the second
    # the rest), `excluded` (red on Windows, each with the reason it is not fixed), and
    # `not_applicable` (cannot run there at all, and says so itself). Both workflows grade
    # `--tier windows` - the whole set - on every push (2026-10-17): the old split graded
    # `must` per push and the rest nightly, and the surface grades must+scheduled, so a
    # scheduled-suite break was invisible to the source line until the surface ran it. Both
    # workflows name a TIER instead of carrying a suite list, because two hand-kept lists
    # drift: a suite that only the product's workflow ran on Windows reached the install
    # surface untested (measured 2026-10-08, tests/test_lane_choice.py).
    _tier = json.loads((BASE / "tests" / "windows-tier.json").read_text(encoding="utf-8"))
    _buckets = {}
    for _key in ("must", "scheduled", "excluded", "not_applicable"):
        _val = _tier.get(_key)
        _buckets[_key] = set()
        _pats = _val if isinstance(_val, list) else sorted(_val or {})
        # `excluded` is the one bucket allowed to be EMPTY, and empty is the goal: a suite that
        # cannot run on a platform says so in its own output, not in a list here.
        if not _pats and _key != "excluded":
            check("the tier file declares %r" % _key, False, sorted(_tier))
        for _pat in _pats:
            _hits = {q.relative_to(BASE).as_posix() for q in BASE.glob(_pat)}
            check("tier %r names %s, which matches no suite" % (_key, _pat),
                  bool(_hits), sorted(_hits))
            _buckets[_key] |= _hits
    _all = {q.relative_to(BASE).as_posix() for q in (BASE / "tests").glob("test_*.py")}
    _declared = set().union(*_buckets.values())
    check("every suite in the tree is declared in the Windows tier exactly once",
          _declared == _all and sum(len(_buckets[k]) for k in _buckets) == len(_all),
          sorted(_all - _declared) + ["twice: %s" % n for n in sorted(_declared)
                                      if sum(n in _buckets[k] for k in _buckets) > 1])
    # `dev_only` is a QUALIFIER, not a fifth bucket: a suite the product does not ship, so the
    # install surface's job can read the same tier file without failing on a grader it has no
    # copy of. It must still be declared runnable above, or it is a name nothing grades.
    _dev_only = list(_tier.get("dev_only") or [])
    _dev_expanded = set()
    for _pat in _dev_only:
        _hits = {q.relative_to(BASE).as_posix() for q in BASE.glob(_pat)}
        check("dev_only names %s, which is not in this tree" % _pat, bool(_hits), sorted(_hits))
        _dev_expanded |= _hits
    check("...and every dev_only suite is still declared somewhere that grades it",
          # `must`/`scheduled` on Windows, or `not_applicable` with its platform declared
          # (tests/test_installer_unix.py: POSIX-only, declared not_applicable because in a
          # graded tier its own skip turned the Windows job red on every run, measured
          # 2026-10-12).
          _dev_expanded and _dev_expanded <= (_buckets["must"] | _buckets["scheduled"]
                                              | _buckets["not_applicable"]),
          sorted(_dev_expanded - (_buckets["must"] | _buckets["scheduled"]
                                  | _buckets["not_applicable"])))
    for _key in ("excluded", "not_applicable"):
        _reasons = _tier.get(_key) or {}
        if _key == "excluded" and not _reasons:
            continue
        check("every %s suite carries a reason" % _key,
              _reasons and all(str(v).strip() for v in _reasons.values()),
              sorted(k for k, v in _reasons.items() if not str(v).strip()))
    _wf_dev = (BASE / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    _wf_prod = (BASE / "maintenance" / "product-files" / "tests.yml").read_text(
        encoding="utf-8")
    check("both Windows jobs name a TIER, not a suite list",
          "--tier windows" in _wf_dev and "--tier windows" in _wf_prod
          and "--exclude tests/" not in _wf_prod,
          [_ln.strip() for _ln in _wf_prod.splitlines() if "--exclude" in _ln][:4])
    _items = json.loads((BASE / "STATUS.json").read_text(encoding="utf-8"))["items"]
    _tier_items = [it for it in _items
                   if it.get("id") == "windows-tier-on-the-install-surface"]
    check("the tier is described by exactly one STATUS.json item",
          len(_tier_items) == 1, [it.get("id") for it in _tier_items])
    if _tier_items:
        _item = _tier_items[0]
        _named = set(_item.get("windows_excluded") or [])
        _na = set(_item.get("windows_not_applicable") or [])
        check("the item names exactly the suites the tier excludes",
              _named == _buckets["excluded"], sorted(_named ^ _buckets["excluded"]))
        check("...and exactly the ones it cannot run here",
              _na == _buckets["not_applicable"], sorted(_na ^ _buckets["not_applicable"]))
        check("...and the two reasons do not overlap (red here vs cannot run here)",
              not (_named & _na), sorted(_named & _na))
        # A suite in the "cannot run here" list must SAY so: run_all.py counts a skip as red, so
        # excluding one is only honest when the suite itself declares the platform it cannot grade
        # (tests/test_update_script.py runs update.sh, a POSIX shell script). A name that fails on
        # Windows without declaring anything belongs in `excluded` instead.
        _undeclared = sorted(n for n in _na
                             if 'os.name != "posix"' not in (BASE / n).read_text(encoding="utf-8"))
        check("every 'cannot run here' suite declares its platform",
              _na and not _undeclared, _undeclared)
        _priv = set((json.loads((BASE / "maintenance" / "product-manifest.json")
                                .read_text(encoding="utf-8")).get("private_suites") or {}))
        _priv = {"tests/%s.py" % k for k in _priv}
        # A suite the product does not ship (`dev_only`) cannot be listed here AND be
        # required to ship: tests/test_installer_unix.py is exactly that shape (dev-only
        # because it needs maintenance/package_assets.py, and POSIX-only on Windows).
        _dev_set = set(_dev_only)
        check("...and every one of them SHIPS or is dev_only",
              not ((_named | _na) & _priv - _dev_set),
              sorted((_named | _na) & _priv - _dev_set))
        # An exclusion is live work, never a settled one: the item stays open while a name is
        # listed. With the list empty, the item is the record of what was hidden and why it came
        # back - and the Windows job is green with nothing excluded.
        check("an exclusion stays live work (the item is open while one is listed)",
              _item.get("state") == "open" if _named else True, _item.get("state"))

    # ---- the changelog reads newest-first ------------------------------------------------
    # CHANGELOG.md declares Keep a Changelog at its head, and every reader scans from the top:
    # a user checking what changed, the notes for the next cut. A section folded in at the
    # wrong line is invisible to every other check - measured 2026-10-15: the 1.1.19 section
    # landed below 1.1.18 (the file read 1.1.18, 1.1.19, 1.1.17...) and shipped that way.
    _cl_rows = []
    for _h in re.findall(r"(?m)^##[ \t]+\[([^\]]+)\]",
                         (BASE / "CHANGELOG.md").read_text(encoding="utf-8")):
        _name = _h.strip()
        if _name.lower() == "unreleased":
            _cl_rows.append((_name, (10 ** 9, 0, 0)))   # the pending section outranks releases
            continue
        _v = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", _name)
        check("the changelog heading [%s] is a version or Unreleased" % _name, bool(_v), _name)
        _cl_rows.append((_name, tuple(int(_p) for _p in _v.groups()) if _v else None))
    _swaps = ["[%s] above [%s]" % (_cl_rows[_i][0], _cl_rows[_i + 1][0])
              for _i in range(len(_cl_rows) - 1)
              if _cl_rows[_i][1] and _cl_rows[_i + 1][1]
              and not _cl_rows[_i][1] > _cl_rows[_i + 1][1]]
    check("the changelog reads newest-first (each section above the older one)",
          not _swaps, _swaps[:4])

    # ---- no undefined globals or uninitialized AugAssign locals in code -----------------
    import builtins
    import symtable
    _builtins = (set(dir(builtins))
                 | {"__file__", "__name__", "__doc__", "__package__", "__spec__",
                    "__annotations__", "WindowsError"})
    _undef_globals = []
    _unbound_aug = []
    for _py in [BASE / "tinycmdr.py", *sorted((BASE / "tools").glob("*.py"))]:
        _src = _py.read_text(encoding="utf-8")
        _top = symtable.symtable(_src, str(_py), "exec")
        _top_def = ({s.get_name() for s in _top.get_symbols()
                     if s.is_assigned() or s.is_imported() or s.is_namespace()}
                    | _builtins)

        def _walk_sym(tbl, enc, py_name=_py.name, top_def=_top_def):
            here = {s.get_name() for s in tbl.get_symbols()
                    if s.is_assigned() or s.is_imported()
                    or s.is_parameter() or s.is_namespace()}
            vis = enc | (here if tbl.get_type() != "class" else set())
            for s in tbl.get_symbols():
                nm = s.get_name()
                if nm.startswith("."):
                    continue
                if s.is_referenced() and (s.is_global()
                                          or (not s.is_local() and not s.is_free())):
                    if nm not in top_def and nm not in vis:
                        _undef_globals.append("%s:%d:%s:%s"
                                              % (py_name, tbl.get_lineno(),
                                                 tbl.get_name(), nm))
            for ch in tbl.get_children():
                _walk_sym(ch, vis)

        _walk_sym(_top, set())
        _tree = ast.parse(_src, str(_py))
        _top_seen = {}
        for _top_node in _tree.body:
            if isinstance(_top_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if _top_node.name in _top_seen:
                    _undef_globals.append("DUPLICATE_TOP_DEF:%s:%s:%d+%d"
                                          % (_py.name, _top_node.name,
                                             _top_seen[_top_node.name], _top_node.lineno))
                _top_seen[_top_node.name] = _top_node.lineno
        for _fn in ast.walk(_tree):
            if not isinstance(_fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            _stores = {a.arg for a in (_fn.args.posonlyargs + _fn.args.args
                                       + _fn.args.kwonlyargs)}
            if _fn.args.vararg:
                _stores.add(_fn.args.vararg.arg)
            if _fn.args.kwarg:
                _stores.add(_fn.args.kwarg.arg)
            _augs = {}

            def _scan_fn(nd, stores=_stores, augs=_augs):
                if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef, ast.Lambda)):
                    if hasattr(nd, "name"):
                        stores.add(nd.name)
                    for d in getattr(nd, "decorator_list", ()):
                        _scan_fn(d)
                    if hasattr(nd, "args"):
                        for d in (nd.args.defaults or []) + [
                                x for x in (nd.args.kw_defaults or []) if x is not None]:
                            _scan_fn(d)
                    return
                if isinstance(nd, (ast.Global, ast.Nonlocal)):
                    stores.update(nd.names)
                    return
                if isinstance(nd, (ast.ListComp, ast.SetComp,
                                   ast.DictComp, ast.GeneratorExp)):
                    for sub in ast.walk(nd):
                        if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                            stores.add(sub.target.id)
                    return
                if isinstance(nd, ast.AugAssign) and isinstance(nd.target, ast.Name):
                    augs.setdefault(nd.target.id, nd.lineno)
                    _scan_fn(nd.value)
                    return
                if isinstance(nd, ast.Name) and isinstance(nd.ctx, ast.Store):
                    stores.add(nd.id)
                    return
                if isinstance(nd, (ast.Import, ast.ImportFrom)):
                    for al in nd.names:
                        stores.add(al.asname or al.name.split(".")[0])
                    return
                if isinstance(nd, ast.ExceptHandler) and nd.name:
                    stores.add(nd.name)
                for ch in ast.iter_child_nodes(nd):
                    _scan_fn(ch)

            for _st in _fn.body:
                _scan_fn(_st)
            for _nm, _ln in _augs.items():
                if _nm not in _stores:
                    _unbound_aug.append("%s:%d:%s:%s" % (_py.name, _ln, _fn.name, _nm))
    check("no undefined global references exist in tinycmdr.py or tools/*.py",
          not _undef_globals, _undef_globals[:8])
    check("no local variable is augmented without initialization in tinycmdr.py or tools/*.py",
          not _unbound_aug, _unbound_aug[:8])

    print("\n%s" % ("all contract checks passed" if not FAILS
                    else "FAILED: %d" % len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
