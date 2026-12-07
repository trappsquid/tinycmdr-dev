"""The safety tiers in config.example.json must equal DEFAULT_CONFIG's.

Every installer writes a new host's config.json FROM config.example.json. Measured
2026-09-25: the example was missing the `robocopy /MOVE` confirm pattern that
DEFAULT_CONFIG and the same release's own changelog both carry (8 vs 9), so a fresh
install shipped without the gate the changelog announced. Nothing caught it: the suites
run against tests/fixture-config.json, which holds ZERO confirm and content patterns, so
"all suites green" said nothing at all about the file the installers copy.

The check below runs against the real tree and then FALSIFIES itself on a copy with the
pattern deleted - a gate that cannot fail grades nothing.

    python tests/test_config_example.py
"""
import ast
import importlib.util
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
FAILS = []


def check(what, cond, detail=""):
    if cond:
        print(f"ok   {what}")
    else:
        FAILS.append(what)
        print(f"FAIL {what}: {detail}")


sys.path.insert(0, str(BASE / "tests"))
import hermetic  # noqa: E402  (the shared "stage what a clean clone lacks" helper)

# maintenance/build-package.py imports the fleet's private inventory (host names, ids,
# secret labels) at module level and raises SystemExit without it - and that file is
# gitignored on purpose. A clean clone has no such thing, so stage the example the repo
# DOES ship as private_rules.py on sys.path; the checks below then grade the real safety
# tiers, which is the only part of the private file this suite needs.
hermetic.private_rules_on_path()

spec = importlib.util.spec_from_file_location(
    "build_package_under_test", BASE / "maintenance" / "build-package.py")
bp = importlib.util.module_from_spec(spec)
sys.modules["build_package_under_test"] = bp
spec.loader.exec_module(bp)

probs = bp.tier_drift()
check("the shipped config.example.json matches DEFAULT_CONFIG's tiers", probs == [], probs)

# The tier check above only compared three guard lists. Every key a host needs is the
# installers' file; four read keys were missing from it for releases without a suite
# noticing. llm.max_call_seconds is deliberately absent (the harness owns the value and
# an update must be able to move it).
_tree = ast.parse((BASE / "tinycmdr.py").read_text(encoding="utf-8"))
_default = None


def _keys_of(node):
    if not isinstance(node, ast.Dict):
        return set()
    return {k.value for k in node.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)}


for _node in _tree.body:
    if (isinstance(_node, ast.Assign)
            and any(getattr(_t, "id", None) == "DEFAULT_CONFIG"
                    for _t in _node.targets)
            and isinstance(_node.value, ast.Dict)):
        _default = {}
        for _k, _v in zip(_node.value.keys, _node.value.values):
            if isinstance(_k, ast.Constant) and isinstance(_k.value, str):
                _default[_k.value] = _keys_of(_v)
        break
check("DEFAULT_CONFIG keys can be read from the tree", isinstance(_default, dict))
_example = json.loads((BASE / "config.example.json").read_text(encoding="utf-8"))
_omitted = {("llm", "max_call_seconds")}
_missing = []
for _sec, _vals in (_default or {}).items():
    for _key in _vals:
        if _key.startswith("_") or (_sec, _key) in _omitted:
            continue
        if _key not in (_example.get(_sec) or {}):
            _missing.append("%s.%s" % (_sec, _key))
check("every DEFAULT_CONFIG key is in the example", not _missing, _missing)
_dynamic = {
    # Read by the harness but intentionally not a shipped default.
    "announce_restart", "ask_question_ttl_hours", "blocked_patterns_extra",
    "confirm_content_patterns_extra", "confirm_patterns_extra", "debug_dump_dir",
    "shell", "profiles", "prompt_cache_key", "reasoning_flags",
    "window_presets", "window_profiles",
}
_extra = []
for _sec, _vals in _example.items():
    if not isinstance(_vals, dict):
        continue
    for _key in _vals:
        if _key.startswith("_") or _key in _dynamic:
            continue
        if _key not in ((_default or {}).get(_sec) or set()):
            _extra.append("%s.%s" % (_sec, _key))
check("the example has no unread non-default key", not _extra, _extra)

# ---- the static known-key table must equal the derivation ------------------------
# tinycmdr.py used to derive this schema at runtime by reading its own source and running
# five regexes over it, once per process (measured 2026-12-07: 30 ms). It is a table now,
# and this is what keeps the table honest: the sources are re-derived here from the tree
# itself, so a key added to DEFAULT_CONFIG, the example or a CONFIG[...] read without a
# matching table entry fails the gate with the key named.
_src_text = (BASE / "tinycmdr.py").read_text(encoding="utf-8")
_known_table = {}
for _node in _tree.body:
    if (isinstance(_node, ast.Assign)
            and any(getattr(_t, "id", None) == "_KNOWN_CONFIG_KEYS"
                    for _t in _node.targets)
            and isinstance(_node.value, ast.Dict)):
        for _k, _v in zip(_node.value.keys, _node.value.values):
            if not (isinstance(_k, ast.Constant) and isinstance(_k.value, str)):
                continue
            if (isinstance(_v, ast.Call)
                    and getattr(_v.func, "id", None) == "frozenset"
                    and _v.args and isinstance(_v.args[0], ast.Set)):
                _known_table[_k.value] = {
                    _e.value for _e in _v.args[0].elts
                    if isinstance(_e, ast.Constant) and isinstance(_e.value, str)}
        break
check("the static known-key table can be read from the tree", bool(_known_table),
      sorted(_known_table))

# `(CONFIG.get("llm") or {}).get("x")` is the same read as CONFIG["llm"].get("x").
_flat = re.sub(r'(CONFIG\s*\.\s*get\(\s*["\'][a-z_]+["\']\s*)\)\s*or\s*\{\}',
               r"\1", _src_text)
_derived = {}
for _sec, _vals in (_default or {}).items():
    _keys = {k for k in _vals if not k.startswith("_")}
    _ex = _example.get(_sec) if isinstance(_example.get(_sec), dict) else {}
    _keys |= {k for k in _ex if not k.startswith("_")}
    _esc = re.escape('"%s"' % _sec)
    for _pat in (
            r'CONFIG\[\s*%s\s*\]\s*\.\s*get\(\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']'
            % _esc,
            r'CONFIG\[\s*%s\s*\]\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']' % _esc,
            r'CONFIG\.get\(\s*%s\s*,\s*\{\}\s*\)\s*\.\s*get\(\s*'
            r'["\']([A-Za-z_][A-Za-z0-9_]*)["\']' % _esc,
            r'CONFIG\.get\(\s*%s\s*\)\s*\.\s*get\(\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']'
            % _esc,
            r'CONFIG\.get\(\s*%s\s*,\s*\{\}\s*\)\[\s*["\']([A-Za-z_][A-Za-z0-9_]*)["\']'
            % _esc):
        _keys |= set(re.findall(_pat, _flat))
    _derived[_sec] = _keys

_missing_keys = sorted("%s.%s" % (_sec, _k)
                       for _sec, _ks in _derived.items()
                       for _k in _ks - _known_table.get(_sec, set()))
_extra_keys = sorted("%s.%s" % (_sec, _k)
                     for _sec, _ks in _known_table.items()
                     for _k in _ks - _derived.get(_sec, set()))
_unknown_sections = sorted(set(_known_table) - set((_default or {}).keys()))
check("the static table names every key a source reads", not _missing_keys, _missing_keys)
check("...and carries no key no source reads", not _extra_keys, _extra_keys)
check("...and no section the shipped defaults do not have", not _unknown_sections,
      _unknown_sections)
# Falsify the comparison: drop one real key from the table and the check must name it.
_broken = {_sec: set(_ks) for _sec, _ks in _known_table.items()}
_broken.get("agent", set()).discard("max_steps")
_broken_missing = [k for _sec, _ks in _derived.items()
                   for k in _ks - _broken.get(_sec, set())]
check("...and a key removed from the table is caught", bool(_broken_missing),
      _broken_missing[:3])

work = Path(tempfile.mkdtemp(prefix="fbcfg-"))
try:
    shutil.copy2(BASE / "tinycmdr.py", work / "tinycmdr.py")
    cfg = json.loads((BASE / "config.example.json").read_text(encoding="utf-8"))
    cfg["agent"]["confirm_patterns"] = [x for x in cfg["agent"]["confirm_patterns"]
                                        if "robocopy" not in x]
    (work / "config.example.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    saved = bp.ROOT
    bp.ROOT = work
    try:
        broken = bp.tier_drift()
    finally:
        bp.ROOT = saved
    check("a tier pattern deleted from the example is REFUSED",
          any("robocopy" in p for p in broken), broken)

    cfg["agent"]["confirm_patterns"].append(r"\bzzz-extra-pattern-not-in-code\b")
    (work / "config.example.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    bp.ROOT = work
    try:
        extra = bp.tier_drift()
    finally:
        bp.ROOT = saved
    check("a pattern the CODE does not have is refused too",
          any("zzz-extra-pattern" in p for p in extra), extra)
finally:
    shutil.rmtree(work, ignore_errors=True)

print()
if FAILS:
    print(f"{len(FAILS)} check(s) failed")
    sys.exit(1)
print("config.example.json and DEFAULT_CONFIG agree on every safety tier")
