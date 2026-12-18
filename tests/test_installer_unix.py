"""The Unix installers, driven end to end on a stubbed host.

Every item below is a defect that shipped in 1.0.21, and every one of them is invisible
to a suite that only reads the scripts:

  The Linux installer aborted at `cat > ~/.config/systemd/user/...` because that
      folder is never created (systemd has no tmpfiles entry for it). A fresh
      Debian/Ubuntu user-mode install - THE door the README prints - died after the
      venv, config.json and .env existed and before any unit, enable or start.
  The token-less install's service story changed twice. It once registered the local
      web page as its lane; that lane was removed, so a lane-less install registered
      nothing and the run said so. The page is BACK as the default door: a lane-less
      install with the page on registers the unit for the page (token minted into .env,
      no chat token), and only --no-web leaves a files-only install.
  config.json shipped 0644 (the macOS writer opened it before `umask 077`; Linux
      hardcoded `chmod 644`) beside a 0600 .env, and the install log was 0644 in /tmp.
  Every documented removal door derived its paths from $HOME, so `sudo bash
      uninstall-tinycmdr-macos.sh` looked in /var/root, found nothing, printed "done."
      and exited 0 - and a `--label <l>` install could not be removed by any door.
  `chown $RUN_USER:$RUN_USER` aborted the install on any host where the group is not
      named after the user (AD/LDAP, `useradd -N`, USERGROUPS_ENAB=no, macOS `staff`).
  The release zip carried permission bits without the file-TYPE bits, so Finder's
      Archive Utility extracted INSTALL-MACOS.command, UNINSTALL-MACOS.command and the
      launcher 0644 (archive half: maintenance/check-package-modes.py).
  The package shipped without maintenance/restart-tinycmdr-macos.sh - the day-two
      command the macOS installer and install/README-macos.md both print.
  The uv fallback was reachable only through a live terminal and `--install-python`
      could not override `--python`, so an unattended install could not complete.

HOW IT STAYS HERMETIC. Nothing here touches the author's live install (`~/tinycmdr`,
launchd `com.tinycmdr.agent`):

  * every path is under a mkdtemp folder, and HOME points into it;
  * `getent`, `systemctl`, `loginctl`, `journalctl`, `launchctl` and `plutil` are STUBS
    earlier on PATH. The getent stub is what keeps the installers out of the real home:
    both now resolve the invoking user's home from the account database, so a real
    getent would send RUN_HOME to the real ~ - and the macOS uninstaller would then edit
    the real ~/.zshrc;
  * the launchd label is `com.tinycmdr.insttest`, never the default, and launchctl is a
    stub, so no real job can be booted out;
  * `--no-path` goes to the macOS installer: /usr/local/bin may well be writable on a
    box that already has a real install, and the wrapper is written there
    unconditionally. The wrapper half is tested against a hand-made wrapper in the
    sandbox home instead;
  * the installs run from a COPY of the shippable files, so a fleet-secrets.env can be
    planted without writing into the repo.

    python tests/test_installer_unix.py
"""
import ast
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile

BASE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "maintenance"))
from package_assets import served_assets  # noqa: E402
FAILS = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok   {name}")
    else:
        FAILS.append(name)
        print(f"FAIL {name}: {detail}")


def mode_of(path):
    """The permission bits, or None when the file is not there."""
    try:
        return stat.S_IMODE(pathlib.Path(path).stat().st_mode)
    except OSError:
        return None


def interpreter():
    """A 3.10-3.12 interpreter for the sandbox installs. The installers refuse anything
    else on purpose (3.9 predates write_text(newline=...), 3.13+ resolves a broken
    mmpy_bot), so picking the wrong one would report the installer's own guard as a test
    failure."""
    cands = []
    if os.environ.get("TINYCMDR_TEST_PYTHON"):
        cands.append(os.environ["TINYCMDR_TEST_PYTHON"])
    cands += ["/opt/homebrew/bin/python3.12", "/usr/local/bin/python3.12", "python3.12",
              "/opt/homebrew/bin/python3.11", "python3.11", "python3.10", sys.executable]
    for c in cands:
        exe = shutil.which(c)
        if not exe:
            continue
        got = subprocess.run([exe, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
                             capture_output=True, text=True)
        if got.returncode == 0 and got.stdout.strip() in ("3.10", "3.11", "3.12"):
            return exe
    return ""


def write_stubs(bindir, user, home, fake_id=False, curl_fails=False, slim=False):
    """A host with systemd, launchd and a stub `id` - and nothing real behind them."""
    bindir.mkdir(parents=True, exist_ok=True)
    stubs = {
        # Only `getent passwd <user>` is read. Answering with the SANDBOX home is what
        # makes a user-mode install hermetic now that the installers resolve the home
        # from the account database instead of trusting $HOME.
        "getent": f'echo "{user}:x:501:20::{home}:/bin/sh"',
        "systemctl": 'case "$*" in *is-active*) echo active ;; '
                     '*is-enabled*) echo enabled ;; *show*MainPID*) echo 4242 ;; esac\nexit 0',
        "loginctl": "exit 0",
        "journalctl": "exit 0",
        "launchctl": "exit 0",
        "plutil": "exit 0",
        # A timing stub, like the fake venv is a build stub: nothing runs behind these
        # installs, so every `sleep` is dead weight - and the post-start page probe sleeps
        # between 15 attempts, which a sandbox must not pay (or it would outlive the
        # suite's timeout). No installer wait is semantic here.
        "sleep": "exit 0",
    }
    if fake_id:
        # A host where the installer does NOT run as the service user and the group is
        # not named after that user - the AD/LDAP shape. `id -un` differs, so
        # the chowns are attempted; `id -gn` answers a group that exists nowhere, so the
        # old `chown user:user` was "illegal group name" and, under `set -e`, the end of
        # the run.
        stubs["id"] = ('case "$*" in\n'
                       '  "-un") echo "someone-else" ;;\n'
                       '  "-gn") echo "tinycmdr-testgrp" ;;\n'
                       '  "-u") echo 501 ;;\n'
                       '  "-g") echo 20 ;;\n'
                       '  "-u "*) echo 501 ;;\n'
                       '  "-gn "*) echo "tinycmdr-testgrp" ;;\n'
                       'esac\nexit 0')
    if curl_fails:
        # The fetch path must be entered without a download ever happening - including
        # the uv shortcut the installer takes first when uv is already on PATH.
        stubs["curl"] = 'echo "curl: (6) stubbed offline" >&2\nexit 6'
        stubs["uv"] = 'echo "uv: stubbed offline" >&2\nexit 1'
    if slim:
        for k in ("getent", "plutil"):
            stubs.pop(k, None)
    for name, body in stubs.items():
        p = bindir / name
        p.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        p.chmod(0o755)
    return bindir


def stub_env(bindir, log, extra=None):
    env = {k: v for k, v in os.environ.items()
           if k not in ("SUDO_USER", "TINYCMDR_MODE", "TINYCMDR_USER", "TINYCMDR_SERVICE",
                        "TINYCMDR_DIR", "TINYCMDR_LABEL", "TINYCMDR_ASK",
                        "TINYCMDR_INSTALL_LOG", "TINYCMDR_PYTHON")}
    env["PATH"] = f"{bindir}:{os.environ.get('PATH', '')}"
    env["TINYCMDR_INSTALL_LOG"] = str(log)
    if extra:
        env.update(extra)
    return env


def run(cmd, env, cwd):
    return subprocess.run([str(c) for c in cmd], env=env, cwd=str(cwd), text=True,
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=300)


def release_sums(dist, asset):
    """The SHA256SUMS a release ships beside its archives, for the one asset staged here.

    A real release carries all eight published files (checked against v1.0.40), but these
    cases stage one archive, so one line is what the door has to find and check.
    """
    digest = hashlib.sha256((dist / asset).read_bytes()).hexdigest()
    (dist / "SHA256SUMS").write_text("%s  %s\n" % (digest, asset), encoding="utf-8")
    return digest


def sandbox_home_env(sb, bindir, log, user, extra=None):
    """`user_py` is set by main(): the Linux installer takes its interpreter from
    $TINYCMDR_PYTHON, and the system python3 on a dev box is often outside the band."""
    user_py = sandbox_home_env.py
    e = {"HOME": str(sb / "home"), "XDG_RUNTIME_DIR": str(sb / "run"),
         "TINYCMDR_USER": user, "TINYCMDR_PYTHON": user_py}
    if extra:
        e.update(extra)
    return stub_env(bindir, log, e)


def package_tree(pkg):
    """A copy of the shippable files, so an install does not read the working tree twice
    and an `install/fleet-secrets.env` can be planted without writing into the repo.

    The set comes from maintenance/build-package.py's SHIP - the ONE manifest - not from
    a list written here: this file used to carry its own, and it omitted assets/ exactly
    like the installers did, so the end-to-end installs below could not see that every
    fresh install served the page without its stylesheet (operator's fresh-install
    report, 2026-10-04). Derive, never re-list.
    """
    bp = (BASE / "maintenance" / "build-package.py").read_text(encoding="utf-8")
    ship = []
    for node in ast.walk(ast.parse(bp)):
        if (isinstance(node, ast.Assign) and node.targets
                and getattr(node.targets[0], "id", "") == "SHIP"):
            ship = ast.literal_eval(node.value)
    pkg.mkdir(parents=True, exist_ok=True)
    for name in ship:
        src = BASE / name
        if src.is_dir():
            shutil.copytree(src, pkg / name, dirs_exist_ok=True)
        elif src.exists():
            (pkg / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, pkg / name)
    # The root-level doors a Finder double-click runs, plus the one-line curl door. Not
    # in SHIP (they are doors, not payload) - and named here on purpose.
    for name in ("install.sh", "INSTALL-MACOS.command", "UNINSTALL-MACOS.command",
                 "launch-tinycmdr.sh"):
        src = BASE / name
        if src.exists():
            shutil.copy2(src, pkg / name)
    return pkg


def check_page_assets(inst, label):
    """Every asset the page's routes serve must LAND in an install.

    1.0.68-1.0.70 copied a hand-written list that never gained assets/ when the page redesign
    added it, so every fresh install served /page.css as a 404 and the page rendered
    as raw unstyled markup (operator's fresh-install report, 2026-10-04). The package
    staged here comes from SHIP now, and the set checked comes from the code
    (maintenance/package_assets.py) - the INSTALLED tree, what a user meets, is graded.
    """
    assets, _stray = served_assets(BASE)
    for rel in sorted(assets) + ["theme.default.toml"]:
        check("%s: the install carries %s" % (label, rel),
              (inst / rel).exists(), "missing from %s" % inst)


def fake_venv(inst, py):
    """Pre-build the venv the installer would build. `python -m venv` plus a pip install
    of mmpy_bot is not something a hermetic suite can run, and both installers skip the
    creation step when the interpreter is already there. This stands in for the venv's
    python: pip and the dependency probe are answered locally, everything else (the
    jget/cfgval/config-writer heredocs) is handed to the real interpreter, because the
    installers run their own Python through it."""
    (inst / "venv" / "bin").mkdir(parents=True, exist_ok=True)
    p = inst / "venv" / "bin" / "python"
    p.write_text(f'#!/bin/sh\n'
                 f'REAL="{py}"\n'
                 f'case "$1" in\n'
                 f'  -V) echo "Python 3.12.11" ;;\n'
                 f'  -m) exit 0 ;;\n'                      # pip install -r requirements.txt
                 f'  */tools/computer_use.py) echo "$@" > "{inst}/.cua-install-called"; exit 0 ;;\n'
                 f'  -c) case "$2" in\n'
                 f'        *importlib.metadata*) echo "9.9.9" ;;\n'
                 f'        *requests*) exit 0 ;;\n'
                 f'        *) exec "$REAL" "$@" ;;\n'
                 f'      esac ;;\n'
                 f'  *) exec "$REAL" "$@" ;;\n'              # the heredoc scripts
                 f'esac\n', encoding="utf-8")
    p.chmod(0o755)


def fleet_env(path, extra=""):
    path.write_text("# planted by tests/test_installer_unix.py\n"
                    "TINYCMDR_MM_TOKEN=abcdef0123456789abcdef0123456789\n"
                    "ANYSEARCH_API_KEY=anys-planted-by-the-test\n" + extra, encoding="utf-8")
    return path


def make_bus(sb):
    """systemd user installs want a session bus; the installer's check is `-S` on the
    node, so leaving a real socket behind is enough."""
    bus = sb / "run" / "bus"
    bus.parent.mkdir(parents=True, exist_ok=True)
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(bus))
    s.close()


def free_port():
    """A loopback port nothing holds right now - the probe must find it dark."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def plan_lan_ips():
    """The addresses the MAC installer's own lookup would find here, so a check can tell
    "printed a real address" from "printed the placeholder" only when the box has one.
    Same order as the installer: the physical `en*` interfaces, then hostname -I."""
    ips = []
    got = subprocess.run(["sh", "-c",
                          "ifconfig -a 2>/dev/null | sed -n 's/^\\(en[0-9][0-9]*\\):.*/\\1/p'"],
                         capture_output=True, text=True)
    for dev in got.stdout.split():
        one = subprocess.run(["ipconfig", "getifaddr", dev], capture_output=True, text=True)
        if one.returncode == 0:
            ips += [x.strip() for x in one.stdout.split()
                    if x.strip() and not x.strip().startswith("169.254.")]
    if not ips:
        got = subprocess.run(["sh", "-c",
                              "hostname -I 2>/dev/null | tr ' ' '\\n' | grep -vE '^127\\.|^169\\.254\\.|^$'"],
                             capture_output=True, text=True)
        ips += [x.strip() for x in got.stdout.split() if x.strip()]
    return ips


def case_linux_user_mode(sb, pkg, bindir, user, py):
    inst = sb / "lin-inst"
    fake_venv(inst, py)
    log = sb / "logs" / "lin-a.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = sandbox_home_env(sb, bindir, log, user)
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--no-start",
               "--mattermost-url", "chat.invalid", "--token", "0123456789abcdef0123456789abcdef",
               "--install-dir", inst], env, pkg)
    unit = sb / "home" / ".config" / "systemd" / "user" / "tinycmdr.service"
    check("the Linux user-mode install exits 0", got.returncode == 0,
          f"rc={got.returncode}; tail: {got.stdout[-500:]}{got.stderr[-300:]}")
    check("the unit's directory is created and the unit written", unit.exists(),
          f"{unit} is not there: {got.stdout[-300:]}")
    text = unit.read_text(encoding="utf-8") if unit.exists() else ""
    execs = [l for l in text.splitlines() if l.startswith("ExecStart")]
    check("the unit starts the chat lane with no extra arguments",
          bool(execs) and execs[0].strip().endswith('tinycmdr.py"'),
          f"ExecStart: {execs}")
    check("...with interpreter and script quoted (a space in HOME must not split argv)",
          bool(execs) and execs[0].startswith('ExecStart="'),
          f"ExecStart: {execs}")
    check("config.json is 0600",
          mode_of(inst / "config.json") == 0o600,
          f"mode {oct(mode_of(inst / 'config.json') or 0)}")
    check(".env is 0600", mode_of(inst / ".env") == 0o600,
          f"mode {oct(mode_of(inst / '.env') or 0)}")
    check("the install log is created 0600", mode_of(log) == 0o600,
          f"mode {oct(mode_of(log) or 0)}")
    check_page_assets(inst, "fresh-install")
    real_group = subprocess.run(["id", "-gn"], capture_output=True, text=True).stdout.strip()
    check("the pre-flight names the primary group from id -gn",
          f"service group: {real_group}" in got.stdout,
          f"expected 'service group: {real_group}' in the output")
    # A re-run from the install's OWN copy - the door the footer names - used to die in
    # the copy loop: every cp was a same-file copy, which cp refuses, and set -euo
    # pipefail killed the run (measured 2026-10-10).
    got2 = run(["bash", inst / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                "--no-deps", "--no-sudoers", "--no-start",
                "--mattermost-url", "chat.invalid",
                "--token", "0123456789abcdef0123456789abcdef",
                "--install-dir", inst], env, inst)
    check("a re-run from the install's own copy exits 0 (same-file cp)",
          got2.returncode == 0,
          f"rc={got2.returncode}; tail: {got2.stdout[-400:]}{got2.stderr[-300:]}")
    check("...and says the files are already in place",
          "already in place" in got2.stdout, got2.stdout[-300:])
    return inst


def case_linux_chown_fallback(sb, pkg, bindir, user, py):
    """The installer is not the service user and the group has another name. The old
    `chown $RUN_USER:$RUN_USER` died right after config.json, leaving no .env and no
    unit."""
    home = sb / "home-chown"
    home.mkdir(parents=True, exist_ok=True)
    inst = sb / "lin-chown"
    fake_venv(inst, py)
    fake = write_stubs(sb / "bin-fakeid", user, home, fake_id=True)
    log = sb / "logs" / "lin-chown.log"
    env = stub_env(fake, log, {"HOME": str(home), "XDG_RUNTIME_DIR": str(sb / "run"),
                               "TINYCMDR_USER": user, "TINYCMDR_PYTHON": py})
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--no-start",
               "--mattermost-url", "chat.invalid", "--token", "0123456789abcdef0123456789abcdef",
               "--install-dir", inst], env, pkg)
    out = got.stdout + got.stderr
    check("the install completes where chown user:user used to abort",
          got.returncode == 0, f"rc={got.returncode}; tail: {got.stdout[-400:]}")
    check("the resolved group is what id -gn answered",
          "service group: tinycmdr-testgrp" in out,
          "no 'service group: tinycmdr-testgrp' in the output")
    check("a failed chown is a named warning, not an exit",
          "could not chown" in out, "no 'could not chown' warning printed")
    check("the install still wrote .env and the unit",
          (inst / ".env").exists()
          and (home / ".config" / "systemd" / "user" / "tinycmdr.service").exists(),
          "a chown failure still cost the install its .env or unit")


def case_linux_no_chat_token(sb, pkg, bindir, user, py):
    """Linux half: no Mattermost and no Telegram token. There is NOTHING REMOTE to
    serve, so the install writes the files but registers no unit, and says so - a service
    started with no lane exits at once, and Restart=always would loop it forever."""
    home = sb / "home-nolane"
    home.mkdir(parents=True, exist_ok=True)
    inst = sb / "lin-nolane"
    fake_venv(inst, py)
    log = sb / "logs" / "lin-nolane.log"
    env = stub_env(bindir, log, {"HOME": str(home), "XDG_RUNTIME_DIR": str(sb / "run"),
                                 "TINYCMDR_USER": user, "TINYCMDR_PYTHON": py})
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--install-dir", inst], env, pkg)
    unit = home / ".config" / "systemd" / "user" / "tinycmdr.service"
    out = got.stdout + got.stderr
    check("no chat token: the install exits 0", got.returncode == 0,
          f"rc={got.returncode}; tail: {got.stdout[-400:]}{got.stderr[-300:]}")
    check("no chat token: no unit is written or enabled", not unit.exists(),
          f"{unit} was written with no lane to run")
    check("no chat token: the run says nothing is served remotely and names --cli/--once",
          "nothing remote" in out.lower() and "--cli" in out and "--once" in out,
          f"the run did not explain the no-lane install: {got.stdout[-400:]}")
    env_text = (inst / ".env").read_text(encoding="utf-8") if (inst / ".env").exists() else ""
    check("no chat token: the page's token is minted into .env (the page is the door)",
          "TINYCMDR_MM_TOKEN=\n" in env_text
          and re.search(r"^TINYCMDR_WEB_TOKEN=.{20,}$", env_text, re.M) is not None,
          f"{[l for l in env_text.splitlines() if '_TOKEN' in l]}")
    return inst


def case_linux_uninstall(sb, pkg, bindir, user, py, inst):
    """Linux half: the folder, the unit and the PATH wrapper go, and a second run
    says there was nothing to remove instead of printing 'done.'."""
    wrapper = sb / "home" / ".local" / "bin" / "tinycmdr"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(f'#!/bin/sh\nexec "{inst}/tinycmdr" "$@"\n', encoding="utf-8")
    env = sandbox_home_env(sb, bindir, sb / "logs" / "lin-uninstall.log", user)
    # With no terminal and no --yes, the removal refuses and leaves
    # everything where it is; --yes is the documented consent.
    refusal = run(["bash", pkg / "install" / "install-tinycmdr.sh", "--uninstall",
                   "--mode", "user", "--install-dir", inst], env, pkg)
    check("an unconfirmed non-tty uninstall refuses instead of deleting",
          refusal.returncode != 0 and inst.exists()
          and "refusing to delete" in refusal.stdout + refusal.stderr,
          f"rc={refusal.returncode}; {refusal.stdout[-200:]}{refusal.stderr[-200:]}")
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "--uninstall",
               "--yes", "--mode", "user", "--install-dir", inst], env, pkg)
    check("a user-mode uninstall exits 0", got.returncode == 0,
          f"rc={got.returncode}; {got.stdout[-300:]}")
    check("the install folder is gone", not inst.exists(), f"{inst} survives")
    check("the unit is gone",
          not (sb / "home" / ".config" / "systemd" / "user" / "tinycmdr.service").exists(),
          "the unit survived")
    check("the PATH wrapper is gone", not wrapper.exists(), f"{wrapper} survives")
    again = run(["bash", pkg / "install" / "install-tinycmdr.sh", "--uninstall",
                 "--yes", "--mode", "user", "--install-dir", inst], env, pkg)
    check("a removal that finds nothing says so",
          "nothing to remove" in again.stdout + again.stderr,
          f"second uninstall printed: {again.stdout.strip()[-200:]}")


def case_linux_secrets_lane(sb, pkg, bindir, user, py):
    """Linux half: the package's fleet-secrets.env carries TINYCMDR_MM_TOKEN, so the
    lane is Mattermost - and the token is written once, from this run."""
    inst = sb / "lin-lane"
    fake_venv(inst, py)
    fleet_env(pkg / "install" / "fleet-secrets.env")
    env = sandbox_home_env(sb, bindir, sb / "logs" / "lin-lane.log", user)
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--no-start",
               "--mattermost-url", "chat.invalid", "--allowed-user", "u1",
               "--install-dir", inst], env, pkg)
    env_text = (inst / ".env").read_text(encoding="utf-8") if (inst / ".env").exists() else ""
    check("the lane is chosen from the secrets file's token",
          "installing WITHOUT a chat account" not in got.stdout
          and "TINYCMDR_MM_TOKEN from" in got.stdout
          and "fleet-secrets.env" in got.stdout,
          f"the run took the no-lane branch, or never read the token: {got.stdout[-300:]}")
    check("the token is written once, with the file's value",
          env_text.count("TINYCMDR_MM_TOKEN=") == 1
          and "TINYCMDR_MM_TOKEN=abcdef0123456789abcdef0123456789" in env_text,
          f"lines: {[l for l in env_text.splitlines() if 'MM_TOKEN' in l]}")
    check("the shared search key rides along",
          "ANYSEARCH_API_KEY=anys-planted-by-the-test" in env_text,
          "the fleet key never reached .env")


def case_linux_secrets_file(sb, pkg, bindir, user, py):
    """Linux half, the switch: --secrets-file names the file, wherever it lives.

    Parity with the macOS installer, which has always taken the path; Linux could only read
    the package's own install/fleet-secrets.env, so a reader feeding a file by path got a
    different answer per platform.
    """
    inst = sb / "lin-secrets"
    fake_venv(inst, py)
    planted = fleet_env(sb / "somewhere-else.env")
    log = sb / "logs" / "lin-secrets.log"
    env = sandbox_home_env(sb, bindir, log, user)
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--no-start",
               "--secrets-file", planted,
               "--mattermost-url", "chat.invalid", "--allowed-user", "u1",
               "--install-dir", inst], env, pkg)
    out = got.stdout + got.stderr
    env_text = (inst / ".env").read_text(encoding="utf-8") if (inst / ".env").exists() else ""
    check("--secrets-file chooses the lane from the file it was given",
          "installing WITHOUT a chat account" not in got.stdout
          and str(planted) in got.stdout,
          f"rc={got.returncode}; {out[-300:]}")
    check("the token is written once, from that file",
          env_text.count("TINYCMDR_MM_TOKEN=") == 1
          and "TINYCMDR_MM_TOKEN=abcdef0123456789abcdef0123456789" in env_text,
          f"lines: {[l for l in env_text.splitlines() if 'MM_TOKEN' in l]}")
    # A path that is not there is a typed mistake, and saying so beats installing without the
    # lane the reader meant to configure.
    missing = sb / "not-here.env"
    got2 = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                "--no-deps", "--no-sudoers", "--no-start",
                "--secrets-file", missing,
                "--install-dir", sb / "lin-missing"], sandbox_home_env(sb, bindir, log, user),
               pkg)
    check("a --secrets-file that does not exist is refused by name",
          got2.returncode != 0 and "does not exist" in (got2.stdout + got2.stderr),
          f"rc={got2.returncode}; {(got2.stdout + got2.stderr)[-200:]}")


def case_macos_install(sb, pkg, bindir, user, py):
    """A real macOS install: files, config, .env and the plist - no load (--no-start),
    no wrapper (--no-path), and a label of our own so no real job is ever involved."""
    inst = sb / "mac-inst"
    fake_venv(inst, py)
    log = sb / "logs" / "mac-install.log"
    env = sandbox_home_env(sb, bindir, log, user, {"TINYCMDR_PYTHON": py})
    # Off macOS this installer installs the FILES and refuses to register anything, so it
    # needs --no-launchd or it stops with "this installer is for macOS" (measured on
    # Ubuntu CI 2026-09-26: rc=1 and every check below it failed). On a Mac the case runs
    # the real launchd path, which is what the label/plist checks are about.
    on_mac = os.uname().sysname == "Darwin"
    args = ["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-start",
            "--no-path", "--python", py, "--label", "com.tinycmdr.insttest",
            "--mattermost-url", "chat.invalid", "--token", "0123456789abcdef0123456789abcdef",
            "--allowed-user", "u1"]
    if not on_mac:
        args.append("--no-launchd")
    got = run([*args, "--install-dir", inst], env, pkg)
    check("the macOS install exits 0", got.returncode == 0,
          f"rc={got.returncode}; tail: {got.stdout[-600:]}{got.stderr[-400:]}")
    label_file = inst / ".tinycmdr-label"
    if on_mac:
        check("the launchd label is recorded in the install folder",
              label_file.exists()
              and label_file.read_text(encoding="utf-8").strip() == "com.tinycmdr.insttest",
              f"{label_file}: {label_file.read_text() if label_file.exists() else 'missing'}")
    else:
        # No launchd, so no job was registered and nothing recorded a label. The check
        # itself runs on the macOS runner (and on any Mac); what is asserted here is that
        # the files landed, below.
        print("SKIP the label half: this host has no launchd (--no-launchd above)")
    check("config.json is 0600 on macOS", mode_of(inst / "config.json") == 0o600,
          f"mode {oct(mode_of(inst / 'config.json') or 0)}")
    check(".env is 0600 on macOS", mode_of(inst / ".env") == 0o600,
          f"mode {oct(mode_of(inst / '.env') or 0)}")
    check("the install log is created 0600 on macOS", mode_of(log) == 0o600,
          f"mode {oct(mode_of(log) or 0)}")
    check("the day-two helper the installer prints is installed",
          (inst / "maintenance" / "restart-tinycmdr-macos.sh").exists(),
          "the install carries no maintenance/restart-tinycmdr-macos.sh")
    check_page_assets(inst, "fresh-install")
    if os.uname().sysname == "Darwin":
        plist = sb / "home" / "Library" / "LaunchAgents" / "com.tinycmdr.insttest.plist"
        check("the plist lands under the INVOKING user's home", plist.exists(),
              f"{plist} is not there")
    else:
        print("SKIP the plist half: launchd is macOS-only")
    if on_mac:
        check("...and the summary says the agent is not loaded (--no-start)",
              "NOT loaded (--no-start)" in got.stdout, got.stdout[-300:])
    else:
        # --no-launchd exits before the summary, with its own truthful line: asserting
        # the macOS wording here failed EVERY Linux run since the check landed.
        check("...and a --no-launchd run says the agent is not registered",
              "files installed, agent not registered" in got.stdout, got.stdout[-300:])
    # A --python that cannot run names the flag and the way through, instead of the old
    # bare "$PY could not run" (measured 2026-10-10).
    broken = sb / "not-a-python"
    broken.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    broken.chmod(0o755)
    got_broken = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y",
                      "--no-launchd", "--python", str(broken)], env, pkg)
    check("a --python that cannot run names the flag and the way through",
          got_broken.returncode == 1
          and "--install-python" in got_broken.stdout + got_broken.stderr,
          f"rc={got_broken.returncode}; out={got_broken.stdout[-200:]}{got_broken.stderr[-200:]}")

    # The Linux door takes --python too (the switch twin of TINYCMDR_PYTHON), and the
    # FLAG wins over the env twin: a missing interpreter is refused by name, with the
    # flag spelled out. Red before this: --python was an unknown switch on Linux.
    missing_py = sb / "not-a-python-linux"
    missing_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    env_lp = sandbox_home_env(sb, bindir, sb / "logs" / "lin-python.log", user,
                              {"TINYCMDR_PYTHON": py})
    got_lp = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                  "--no-deps", "--no-sudoers", "--python", str(missing_py),
                  "--install-dir", sb / "lin-python"], env_lp, pkg)
    out_lp = got_lp.stdout + got_lp.stderr
    check("Linux: a --python that cannot run is refused by name, and beats the env twin",
          got_lp.returncode == 1 and "no python found" in out_lp and "--python" in out_lp,
          f"rc={got_lp.returncode}; {out_lp[-300:]}")

    # A python that cannot build venvs gets the exact fix - and the message stops
    # guessing at package managers: non-root dies in pre-flight, root at the venv
    # step, and both name --python as the way through.
    nv_py = sb / "no-venv-python"
    nv_py.write_text("#!/bin/sh\ncase \"$*\" in *ensurepip*) exit 1;; esac\nexit 0\n",
                     encoding="utf-8")
    nv_py.chmod(0o755)
    env_nv = sandbox_home_env(sb, bindir, sb / "logs" / "lin-novenv.log", user)
    got_nv = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                  "--no-deps", "--no-sudoers", "--python", str(nv_py),
                  "--install-dir", sb / "lin-novenv"], env_nv, pkg)
    out_nv = got_nv.stdout + got_nv.stderr
    check("Linux: a python without venv support gets the fix named, and --python",
          got_nv.returncode == 1 and "venv" in out_nv and "--python" in out_nv,
          f"rc={got_nv.returncode}; {out_nv[-400:]}")
    # An install dir with a space AND an ampersand: the sed substitution used to eat the
    # & (it means "the matched text") and write a corrupted plist path (measured
    # 2026-10-10).
    inst3 = sb / "mac-inst & co"
    fake_venv(inst3, py)
    amp_args = ["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-start",
                "--no-path", "--python", py, "--label", "com.tinycmdr.amp",
                "--install-dir", str(inst3)]
    if not on_mac:
        amp_args.insert(3, "--no-launchd")
    got_amp = run(amp_args, env, pkg)
    check("an install dir with & and a space installs", got_amp.returncode == 0,
          f"rc={got_amp.returncode}; tail: {got_amp.stdout[-300:]}{got_amp.stderr[-300:]}")
    if os.uname().sysname == "Darwin":
        amp_plist = sb / "home" / "Library" / "LaunchAgents" / "com.tinycmdr.amp.plist"
        check("...and the plist carries the escaped real path",
              amp_plist.exists()
              and "mac-inst &amp; co" in amp_plist.read_text(encoding="utf-8")
              and "__APP__" not in amp_plist.read_text(encoding="utf-8"),
              amp_plist.read_text(encoding="utf-8")[:200] if amp_plist.exists() else "no plist")
    else:
        print("SKIP the plist-escape half: launchd is macOS-only")
    # A plain re-run (no --force) is the documented "add a lane" door, and the blanket
    # refusal in the installer made that advice a dead end (measured 2026-10-10).
    cfg_before = (inst / "config.json").read_bytes()
    got2 = run([*args, "--install-dir", inst], env, pkg)
    check("a plain re-run over the install exits 0 (no --force needed)",
          got2.returncode == 0,
          f"rc={got2.returncode}; tail: {got2.stdout[-400:]}{got2.stderr[-300:]}")
    check("...and config.json is kept byte-for-byte",
          (inst / "config.json").read_bytes() == cfg_before,
          "config.json changed on a plain re-run")
    # ...and the same run from the install's OWN copy, where every cp is a same-file
    # copy (cp refuses those; set -e then killed the run - measured 2026-10-10).
    got3 = run([args[0], inst / "install" / "install-tinycmdr-macos.sh", *args[2:],
                "--install-dir", inst], env, inst)
    check("a re-run from the install's own copy exits 0 (same-file cp)",
          got3.returncode == 0,
          f"rc={got3.returncode}; tail: {got3.stdout[-400:]}{got3.stderr[-300:]}")
    # A foreign default-label plist must not stop a --no-launchd (files-only) run: that
    # run never touches launchd, and the guard used to refuse it anyway (measured
    # 2026-10-10).
    la = sb / "home" / "Library" / "LaunchAgents"
    la.mkdir(parents=True, exist_ok=True)
    (la / "com.tinycmdr.agent.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
        "<key>Label</key><string>com.tinycmdr.agent</string>"
        "<key>ProgramArguments</key><array>"
        "<string>/somewhere/else/venv/bin/python</string>"
        "<string>/somewhere/else/tinycmdr.py</string></array></dict></plist>",
        encoding="utf-8")
    inst2 = sb / "mac-inst-nolaunchd"
    fake_venv(inst2, py)
    got4 = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y",
                "--no-launchd", "--no-path", "--python", py, "--install-dir", inst2],
               env, pkg)
    check("a --no-launchd install is not stopped by another install's label",
          got4.returncode == 0,
          f"rc={got4.returncode}; tail: {got4.stdout[-400:]}")
    # Remove the plant: later cases share this sandbox home, and a foreign default-label
    # plist would decide for them what this check decided for its own run.
    (la / "com.tinycmdr.agent.plist").unlink()
    return inst


def case_macos_uninstall(sb, pkg, bindir, user, py, inst):
    """The documented `sudo`-form removal really removes. SUDO_USER with a
    /var/root-shaped HOME is the repro - the old uninstaller derived every path from
    $HOME, so it looked in that fake root home, found nothing and printed 'done.'."""
    home = sb / "home"
    plist = home / "Library" / "LaunchAgents" / "com.tinycmdr.insttest.plist"
    wrapper = home / ".local" / "bin" / "tinycmdr"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(f'#!/bin/sh\nexec "{inst}/tinycmdr" "$@"\n', encoding="utf-8")
    zshrc = home / ".zshrc"
    zshrc.write_text('# existing line\n\n# tinycmdr\nexport PATH="$HOME/.local/bin:$PATH"\n',
                     encoding="utf-8")
    rootish = sb / "root-home"
    rootish.mkdir(parents=True, exist_ok=True)
    env = stub_env(bindir, sb / "logs" / "mac-uninstall.log",
                   {"HOME": str(rootish), "SUDO_USER": user,
                    "XDG_RUNTIME_DIR": str(sb / "run")})
    # No terminal and no --yes -> refuse, folder intact.
    refusal = run(["bash", pkg / "install" / "uninstall-tinycmdr-macos.sh",
                   "--install-dir", inst], env, pkg)
    check("an unconfirmed non-tty macOS uninstall refuses instead of deleting",
          refusal.returncode != 0 and inst.exists()
          and "refusing to delete" in refusal.stdout + refusal.stderr,
          f"rc={refusal.returncode}; {refusal.stdout[-200:]}{refusal.stderr[-200:]}")
    got = run(["bash", pkg / "install" / "uninstall-tinycmdr-macos.sh",
               "--yes", "--install-dir", inst], env, pkg)
    check("the documented removal exits 0", got.returncode == 0,
          f"rc={got.returncode}; tail: {got.stdout[-400:]}{got.stderr[-300:]}")
    check("the install folder is gone under the sudo-shaped environment",
          not inst.exists(), f"{inst} survives")
    check("the PATH wrapper in the invoking user's home is gone", not wrapper.exists(),
          f"{wrapper} survives")
    check("the '# tinycmdr' PATH line is gone",
          "# tinycmdr" not in zshrc.read_text(encoding="utf-8"),
          zshrc.read_text(encoding="utf-8"))
    if os.uname().sysname == "Darwin":
        check("the --label install's plist is gone (the label was read back)",
              not plist.exists(), f"{plist} survived its own install's removal")
    else:
        print("SKIP the plist half: launchd is macOS-only")
    again = run(["bash", pkg / "install" / "uninstall-tinycmdr-macos.sh",
                 "--install-dir", inst], env, pkg)
    check("a macOS removal that finds nothing says so",
          "nothing to remove" in again.stdout + again.stderr,
          f"second uninstall printed: {again.stdout.strip()[-200:]}")


def case_macos_secrets_lane(sb, pkg, bindir, user, py):
    """--secrets-file carries the bot token, so the lane is Mattermost and the token
    is written once. Before this, the lane branch ran first and wrote an empty
    `TINYCMDR_MM_TOKEN=` ahead of the file's real line - and the build reads the FIRST
    occurrence."""
    inst = sb / "mac-secrets"
    fake_venv(inst, py)
    secrets = fleet_env(sb / "fleet-secrets.env")
    env = sandbox_home_env(sb, bindir, sb / "logs" / "mac-secrets.log", user,
                           {"TINYCMDR_PYTHON": py})
    got = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-launchd",
               "--no-path", "--python", py, "--secrets-file", secrets,
               "--mattermost-url", "chat.invalid", "--allowed-user", "u1",
               "--install-dir", inst], env, pkg)
    env_text = (inst / ".env").read_text(encoding="utf-8") if (inst / ".env").exists() else ""
    cfg = (inst / "config.json").read_text(encoding="utf-8") if (inst / "config.json").exists() else ""
    check("macOS: the lane comes from the secrets file's token",
          "installing WITHOUT a chat account" not in got.stdout
          and "TINYCMDR_MM_TOKEN from" in got.stdout,
          f"rc={got.returncode}; {got.stdout[-400:]}")
    check("macOS: exactly one TINYCMDR_MM_TOKEN line, with the file's value",
          env_text.count("TINYCMDR_MM_TOKEN=") == 1
          and "TINYCMDR_MM_TOKEN=abcdef0123456789abcdef0123456789" in env_text,
          f"lines: {[l for l in env_text.splitlines() if 'MM_TOKEN' in l]}")
    check("macOS: the server lands in config.json for the chat lane",
          '"url": "chat.invalid"' in cfg, "mattermost.url was not written")


def case_help_and_footer(sb, pkg, bindir, user, py):
    """--help prints the whole header, and a headless install.sh leaks no /dev/tty
    error and names the platform's installer in its footer."""
    env = sandbox_home_env(sb, bindir, sb / "logs" / "help.log", user)
    mac_help = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "--help"],
                   env, pkg)
    body = mac_help.stdout
    check("macOS --help lists --no-path and --force-python",
          "--no-path" in body and "--force-python" in body,
          "one of the two switches is still undocumented")
    check("macOS --help prints the header to its last line",
          "secret in a file nobody thinks to delete" in body,
          "the usage range still stops early: " + repr(body[-120:]))
    check("macOS --help names the 3.10-3.12 band", "3.10-3.12" in body,
          "the band is not stated in the installer help")
    lin_help = run(["bash", pkg / "install" / "install-tinycmdr.sh", "--help"], env, pkg)
    check("Linux --help lists --no-path and --python",
          "--no-path" in lin_help.stdout and "--python" in lin_help.stdout,
          "the Linux help does not document --no-path / --python")
    check("Linux --help prints the header to its last line",
          "nobody thinks to delete" in lin_help.stdout,
          "the usage range still stops early: " + repr(lin_help.stdout[-120:]))

    # The head of this installer used to be `USER_HOME="$(getent passwd ...)"` with no guard:
    # on a host without getent it exited 127 with NO output, before parsing an argument - so
    # --help printed nothing and the script's own "this installer is for Debian/Ubuntu hosts"
    # never ran. A getent that fails stands in for such a host here,
    # on any platform, so the check has teeth on the Linux runner too.
    nogetent = sb / "bin-nogetent"
    nogetent.mkdir(parents=True, exist_ok=True)
    (nogetent / "getent").write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    (nogetent / "getent").chmod(0o755)
    env2 = sandbox_home_env(sb, bindir, sb / "logs" / "help2.log", user)
    env2["PATH"] = f"{nogetent}:{env2['PATH']}"
    bare = run(["bash", pkg / "install" / "install-tinycmdr.sh", "--help"], env2, pkg)
    check("Linux --help still works where getent fails (no silent exit 127)",
          bare.returncode == 0 and "install-tinycmdr.sh - install tinycmdr" in bare.stdout,
          f"rc={bare.returncode}; out={bare.stdout[:80]!r} err={bare.stderr[:120]!r}")

    # install.sh, headlessly, against a local archive: the footer must name THIS
    # platform's installer, and the /dev/tty probe must not print an error.
    dist = sb / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    ver = re.search(r'^VERSION = "(.*?)"',
                    (pkg / "tinycmdr.py").read_text(encoding="utf-8"), re.M).group(1)
    darwin = os.uname().sysname == "Darwin"
    asset = "tinycmdr-macos.zip" if darwin else "tinycmdr-linux.tar.gz"
    installer = "install/install-tinycmdr-macos.sh" if darwin else "install/install-tinycmdr.sh"
    stage = sb / "stage" / f"tinycmdr-{ver}"
    (stage / "install").mkdir(parents=True, exist_ok=True)
    shutil.copy2(pkg / "tinycmdr.py", stage / "tinycmdr.py")
    shutil.copy2(pkg / installer, stage / installer)
    if darwin:
        import zipfile
        with zipfile.ZipFile(dist / asset, "w") as z:
            for f in sorted((sb / "stage").rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(sb / "stage").as_posix())
    else:
        import tarfile
        with tarfile.open(dist / asset, "w:gz") as t:
            t.add(stage, arcname=f"tinycmdr-{ver}")
    # A release directory is the archive PLUS its SHA256SUMS: install.sh checks the
    # download against it before unpacking anything, so a fixture without the sums
    # file is not the door under test - it is a broken release, and the run stops there.
    release_sums(dist, asset)
    got = run(["bash", pkg / "install.sh", "--help"],
              stub_env(bindir, sb / "logs" / "installsh.log",
                       {"HOME": str(sb / "home"), "TINYCMDR_URL": f"file://{dist}"}), pkg)
    combined = got.stdout + got.stderr
    check("a headless install.sh prints no /dev/tty error", "/dev/tty" not in combined,
          "leaked: " + repr([l for l in combined.splitlines() if "/dev/tty" in l]))
    check("install.sh's footer names the platform's installer",
          f"bash ~/tinycmdr/{installer} --uninstall" in got.stdout,
          f"footer:\n{got.stdout[-400:]}")
    if darwin:
        check("install.sh's footer does not offer the Linux installer on macOS",
              "bash ~/tinycmdr/install/install-tinycmdr.sh " not in got.stdout,
              "the Linux installer is still printed on macOS")


def case_download_sums(sb, pkg, bindir, user, py):
    """The one-line door checks the download against the SHA256SUMS it ships beside.

    The README documents this by hand, and the pipe-to-bash path - the door the README
    leads with - had no check at all (measured 2026-09-29: neither install.sh nor
    install/install-tinycmdr.sh mentioned SHA256SUMS, sha256 or shasum anywhere). Nothing
    here can reach an installer: the archive is a stub, so every run stops at the download
    checks or at the package checks just after them.
    """
    dist = sb / "dist-sums"
    dist.mkdir(parents=True, exist_ok=True)
    asset = "tinycmdr-macos.zip" if os.uname().sysname == "Darwin" else "tinycmdr-linux.tar.gz"
    (dist / asset).write_text("not really an archive\n", encoding="utf-8")
    real = hashlib.sha256((dist / asset).read_bytes()).hexdigest()

    def door(extra=None):
        return run(["bash", pkg / "install.sh"],
                   stub_env(bindir, sb / "logs" / "sums.log",
                            {"HOME": str(sb / "home"), "TINYCMDR_URL": f"file://{dist}",
                             **(extra or {})}), pkg)

    (dist / "SHA256SUMS").write_text("%s  %s\n" % ("0" * 64, asset), encoding="utf-8")
    got = door()
    both = got.stdout + got.stderr
    check("a download that does not match SHA256SUMS is refused",
          got.returncode != 0 and "does not match SHA256SUMS" in both, both[-300:])
    check("...and nothing is unpacked when it is",
          "unpacking" not in both, both[-300:])

    (dist / "SHA256SUMS").write_text("%s  %s\n" % (real, "tinycmdr-win.zip"), encoding="utf-8")
    got = door()
    both = got.stdout + got.stderr
    check("a SHA256SUMS that does not cover this asset is refused",
          "does not cover" in both, both[-300:])

    (dist / "SHA256SUMS").unlink()
    got = door()
    both = got.stdout + got.stderr
    check("a release with no SHA256SUMS at all is refused",
          got.returncode != 0 and "cannot be checked" in both, both[-300:])
    got = door({"TINYCMDR_NO_SUMS": "1"})
    both = got.stdout + got.stderr
    check("...and TINYCMDR_NO_SUMS=1 is the deliberate way past that",
          "TINYCMDR_NO_SUMS=1 says carry on" in both, both[-300:])

    release_sums(dist, asset)
    got = door()
    both = got.stdout + got.stderr
    check("a matching download gets past verification",
          "matches SHA256SUMS" in both, both[-300:])


def run_on_tty(cmd, env, cwd):
    """Run a command with a CONTROLLING terminal whose stdin is NOT it - the `curl | bash`
    shape - so install.sh's `exec 3</dev/tty` branch is the one that runs. Returns
    (exit code, everything printed). `pty` is imported here on purpose: this suite
    returns its Windows skip before any case runs, and `pty` does not exist there."""
    import pty
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir(str(cwd))
            fd = os.open(os.devnull, os.O_RDONLY)
            os.dup2(fd, 0)
            os.execve(str(cmd[0]), [str(c) for c in cmd], env)
        except BaseException as e:                               # noqa: BLE001
            os.write(2, ("exec failed: %r\n" % (e,)).encode())
            os._exit(99)
    out = b""
    try:
        while True:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
    finally:
        os.close(master)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), out.decode("utf-8", "replace")


def case_install_sh_reports_failure(sb, pkg, bindir, user, py):
    """The pipe-to-bash door must report a FAILED install as failed.

    The handoff borrows the terminal for the installer's questions and closes that fd
    right after; the single `rc=$?` after the whole if/elif/else read the status of
    `exec 3<&-` - which is 0 - so the door printed its success footer and exited 0 for an
    installer that exited 3 (measured 2026-10-07: an installer exiting 3 through the real
    door gave exit code 0). This drives the real door on a pty, so the borrowing branch
    is the one taken, against a package whose installer fails.
    """
    ver = re.search(r'^VERSION = "(.*?)"',
                    (pkg / "tinycmdr.py").read_text(encoding="utf-8"), re.M).group(1)
    darwin = os.uname().sysname == "Darwin"
    asset = "tinycmdr-macos.zip" if darwin else "tinycmdr-linux.tar.gz"
    installer = "install/install-tinycmdr-macos.sh" if darwin else "install/install-tinycmdr.sh"
    root = sb / "stage-fail"
    stage = root / f"tinycmdr-{ver}"
    (stage / "install").mkdir(parents=True, exist_ok=True)
    shutil.copy2(pkg / "tinycmdr.py", stage / "tinycmdr.py")
    (stage / installer).write_text(
        '#!/bin/sh\necho "the stub installer could not do its job" >&2\nexit 3\n',
        encoding="utf-8")
    dist = sb / "dist-fail"
    dist.mkdir(parents=True, exist_ok=True)
    if darwin:
        import zipfile
        with zipfile.ZipFile(dist / asset, "w") as z:
            for f in sorted(root.rglob("*")):
                if f.is_file():
                    z.write(f, f.relative_to(root).as_posix())
    else:
        import tarfile
        with tarfile.open(dist / asset, "w:gz") as t:
            t.add(stage, arcname=f"tinycmdr-{ver}")
    release_sums(dist, asset)
    env = stub_env(bindir, sb / "logs" / "installsh-fail.log",
                   {"HOME": str(sb / "home"), "TINYCMDR_URL": f"file://{dist}"})
    rc, out = run_on_tty(["/bin/bash", pkg / "install.sh"], env, pkg)
    check("install.sh exits with the installer's own code",
          rc == 3, f"rc={rc}; out={out[-300:]!r}")
    check("...and names the failure", "the installer exited 3" in out, out[-300:])
    check("...and does not print the success footer",
          "the unpacked folder was temporary" not in out, out[-300:])


def case_archive_and_python(sb, pkg, bindir, user, py):
    """In the built archive, and the refusals."""
    got = subprocess.run([sys.executable, str(BASE / "maintenance" / "check-package-modes.py")],
                         capture_output=True, text=True, cwd=str(BASE), timeout=900)
    if os.uname().sysname == "Darwin":
        check("ditto extracts every door of the built zip as 0755",
              got.returncode == 0,
              f"rc={got.returncode}\n{got.stdout[-700:]}{got.stderr[-300:]}")
    elif got.returncode == 3:
        print("SKIP the extraction half: ditto is macOS-only\n" + got.stdout.strip())
    else:
        check("SHIP's maintenance/ entries equal ALLOWED_MAINTENANCE",
              got.returncode == 0, f"rc={got.returncode}\n{got.stdout[-500:]}")

    # A 3.9 interpreter is refused with the band named, even under -y - no amount of
    # consenting makes Path.write_text(newline=...) work - and the refusal names the
    # switch that does.
    fake39 = sb / "fake39" / "python3.9"
    fake39.parent.mkdir(parents=True, exist_ok=True)
    fake39.write_text('#!/bin/sh\n'
                      'case "$1" in\n'
                      '  -V) echo "Python 3.9.6" ;;\n'
                      '  -c) echo "3.9" ;;\n'
                      'esac\nexit 0\n', encoding="utf-8")
    fake39.chmod(0o755)
    log = sb / "logs" / "py39.log"
    env = sandbox_home_env(sb, bindir, log, user, {"TINYCMDR_PYTHON": py})
    got = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-launchd",
               "--python", fake39, "--install-dir", sb / "py39-inst"], env, pkg)
    out = got.stdout + got.stderr
    check("python 3.9 is refused, with the band named",
          got.returncode != 0 and "3.10-3.12" in out and "3.9" in out,
          f"rc={got.returncode}; {out[-400:]}")
    check("the 3.9 refusal names --install-python", "--install-python" in out,
          "the refusal does not name the switch that would work")

    # --install-python beats an explicit --python. curl is stubbed to fail, so the
    # fetch is ATTEMPTED and the run ends there - no download, and never the 3.9 refusal.
    offline = write_stubs(sb / "bin-offline", user, sb / "home", curl_fails=True)
    env2 = sandbox_home_env(sb, offline, sb / "logs" / "pyfetch.log", user)
    got = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-launchd",
               "--python", fake39, "--install-python",
               "--install-dir", sb / "pyfetch-inst"], env2, pkg)
    out = got.stdout + got.stderr
    check("--install-python wins over --python (it fetches instead of refusing)",
          got.returncode != 0 and "too old" not in out
          and ("could not download uv" in out or "uv could not fetch python 3.12" in out),
          f"rc={got.returncode}; {out[-400:]}")


sandbox_home_env.py = ""      # filled in main(), read by the helper above


def serve_models(ids, key=None):
    """A stub /v1/models on a loopback port - what the installer's probe is aimed at.

    With `key`, the handler REQUIRES `Authorization: Bearer <key>` and answers 401
    otherwise, so a test can stand in for a hosted provider that authenticates /models."""
    import http.server
    import json as _json
    import socketserver
    import threading

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.rstrip("/").endswith("/models"):
                if key and self.headers.get("Authorization") != "Bearer " + key:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = _json.dumps({"data": [{"id": i} for i in ids]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1], srv


def run_with_stdin(cmd, env, cwd, stdin_text):
    return subprocess.run([str(c) for c in cmd], env=env, cwd=str(cwd), text=True,
                          capture_output=True, input=stdin_text, timeout=300)


def case_linux_without_systemd(sb, pkg, bindir, user, py):
    """Containers, WSL2 and CI runners have no systemctl: the files-only door and the
    uninstall must work there, and a run that WOULD need systemd must say what to do
    (measured 2026-10-10: both died at pre-flight, naming no way forward)."""
    nobin = write_stubs(sb / "bin-nosystemd", user, sb / "home")
    for gone in ("systemctl", "loginctl"):
        (nobin / gone).unlink()
    inst = sb / "lin-nosysd"
    fake_venv(inst, py)
    log = sb / "logs" / "lin-nosysd.log"
    env = sandbox_home_env(sb, nobin, log, user)
    got = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
               "--no-deps", "--no-sudoers", "--no-service", "--no-web",
               "--install-dir", inst], env, pkg)
    check("a files-only install works without systemctl",
          got.returncode == 0,
          f"rc={got.returncode}; tail: {got.stdout[-400:]}{got.stderr[-300:]}")
    # ...and with no session BUS either: make_bus() leaves a socket here, so the run
    # above never met the gate. A container has no bus, and the files-only door used to
    # die there before --no-service was ever read (end-to-end in an ubuntu container,
    # 2026-10-11).
    env_nobus = dict(env)
    env_nobus["XDG_RUNTIME_DIR"] = str(sb / "run-nobus")
    inst2 = sb / "lin-nobus"
    fake_venv(inst2, py)
    got0 = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                "--no-deps", "--no-sudoers", "--no-service", "--no-web",
                "--install-dir", inst2], env_nobus, pkg)
    check("...and with no session bus, --no-service still installs the files",
          got0.returncode == 0 and (inst2 / "tinycmdr.py").exists(),
          f"rc={got0.returncode}; out={got0.stdout[-300:]}{got0.stderr[-300:]}")
    got2 = None
    if any((pathlib.Path(p) / "systemctl").exists()
           for p in os.environ.get("PATH", "").split(os.pathsep) if p):
        # The refusal below is the no-systemd door, and this host HAS one: the stub dir
        # cannot hide a later systemctl (and the fabricated bus socket then sends the
        # run into the real one), so the premise cannot be built here. Graded on hosts
        # that really lack it - and in the docker gate (tc-linux-gate).
        print("SKIP the --no-service refusal: this host has a real systemctl")
    else:
        got2 = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                    "--no-deps", "--no-sudoers", "--install-dir", inst], env, pkg)
        check("...while a run that needs systemd names --no-service instead",
              got2.returncode == 1 and "--no-service" in (got2.stdout + got2.stderr),
              f"rc={got2.returncode}; out={got2.stdout[-300:]}{got2.stderr[-300:]}")
    got3 = run(["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
                "--uninstall", "--install-dir", inst], env, pkg)
    check("...and an uninstall works without systemctl",
          got3.returncode == 0 and not inst.exists(),
          f"rc={got3.returncode}; exists={inst.exists()}; out={got3.stdout[-200:]}")


def case_web_port_validation(sb, pkg, bindir, user, py):
    """--web-port with a typo used to be swallowed (the config writer's int() failed
    into a try/except) and the page came up on the default port (measured 2026-10-10:
    --web-port 88O0 installed "fine").

    A VALID port must LAND in config.json: setdefault kept the example's 8790 while the
    installer's summary printed the flag (measured 2026-10-31 by the launchd smoke - the
    bot bound 8790, the live bot's port, and exited saying the page was already served).
    """
    log = sb / "logs" / "webport.log"
    env = sandbox_home_env(sb, bindir, log, user)
    for label, script in (("Linux", "install/install-tinycmdr.sh"),
                          ("macOS", "install/install-tinycmdr-macos.sh")):
        got = run(["bash", pkg / script, "-y", "--web-port", "88O0"], env, pkg)
        check("%s: a non-numeric --web-port is refused" % label,
              got.returncode == 1
              and "--web-port needs a port number" in got.stdout + got.stderr,
              f"rc={got.returncode}; out={got.stdout[-200:]}{got.stderr[-200:]}")
        got2 = run(["bash", pkg / script, "-y", "--web-port", "70000"], env, pkg)
        check("%s: an out-of-range --web-port is refused" % label,
              got2.returncode == 1 and "1-65535" in got2.stdout + got2.stderr,
              f"rc={got2.returncode}; out={got2.stdout[-200:]}{got2.stderr[-200:]}")

        inst = sb / ("webport-" + label.lower())
        if label == "Linux":
            args = ["bash", pkg / script, "-y", "--mode", "user", "--no-deps",
                    "--no-sudoers", "--no-service", "--web-port", "18790",
                    "--install-dir", str(inst)]
        else:
            args = ["bash", pkg / script, "-y", "--no-launchd", "--no-path",
                    "--python", py, "--label", "com.tinycmdr.webport",
                    "--web-port", "18790", "--install-dir", str(inst)]
        got3 = run(args, env, pkg)
        cfg = {}
        try:
            cfg = json.loads((inst / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        check("%s: a valid --web-port lands in config.json" % label,
              got3.returncode == 0 and ((cfg.get("web") or {}).get("port") == 18790),
              f"rc={got3.returncode}; port={(cfg.get('web') or {}).get('port')}; "
              f"out={got3.stdout[-300:]}{got3.stderr[-200:]}")


def case_installer_probes_endpoint(sb, pkg, bindir, user, py):
    """The interactive installer asks, PROBES, and offers what it advertised.

    if your link is even reachable before it continues on with the rest of the install" - and
    a typo at this one question used to be invisible until the first request failed. Two
    runs: a live stub endpoint (reachable, and the model chosen by NUMBER from its list) and
    a dead one typed three times (kept, with the command that fixes it). TINYCMDR_ASK=1 is
    what turns the questions on with a pipe; every later answer is empty, so it takes its
    defaults and the install still completes.
    """
    port, srv = serve_models(["qwen3-14b", "glm-4.6"])
    try:
        inst = sb / "probe-inst"
        fake_venv(inst, py)
        log = sb / "logs" / "probe.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = sandbox_home_env(sb, bindir, log, user, extra={"TINYCMDR_ASK": "1"})
        url = "http://127.0.0.1:%d/v1" % port
        # The interactive order, with the chat token given as a flag: Mattermost server,
        # Mattermost user id, Telegram lane, THEN the endpoint kind (local/cloud) and its
        # model. Empty lines take the defaults, which is what the later questions get too.
        answers = "\n".join(["", "n", "", url, "2"] + [""] * 8) + "\n"
        got = run_with_stdin(
            ["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
             "--no-deps", "--no-sudoers", "--no-start", "--install-dir", inst],
            env, pkg, answers)
        written = json.loads((inst / "config.json").read_text(encoding="utf-8"))
        check("a live endpoint is reported reachable, with what it advertises",
              "reachable" in got.stdout and "qwen3-14b" in got.stdout
              and "glm-4.6" in got.stdout,
              f"rc={got.returncode}; tail: {got.stdout[-600:]}{got.stderr[-300:]}")
        check("...and the model id can be given as a NUMBER in that list",
              written["llm"]["model"] == "glm-4.6" and written["llm"]["base_url"] == url,
              f"model={written['llm'].get('model')} url={written['llm'].get('base_url')}")

        inst2 = sb / "probe-inst-dead"
        fake_venv(inst2, py)
        log2 = sb / "logs" / "probe-dead.log"
        env2 = sandbox_home_env(sb, bindir, log2, user, extra={"TINYCMDR_ASK": "1"})
        dead = "http://127.0.0.1:9/v1"
        answers2 = "\n".join(["", "n", "", dead, dead, dead] + [""] * 8) + "\n"
        got2 = run_with_stdin(
            ["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
             "--no-deps", "--no-sudoers", "--no-start", "--install-dir", inst2],
            env2, pkg, answers2)
        check("an endpoint that does not answer is checked again, three times",
              got2.stdout.count("no answer from") == 3, got2.stdout[-600:])
        check("...then kept, naming the command that fixes it later",
              "keeping it anyway" in got2.stdout and "tinycmdr model endpoint" in got2.stdout,
              got2.stdout[-400:])
        written2 = json.loads((inst2 / "config.json").read_text(encoding="utf-8"))
        check("...and the install still completes rather than becoming a wall",
              got2.returncode == 0 and written2["llm"]["base_url"] == dead,
              f"rc={got2.returncode}; url={written2['llm'].get('base_url')}")
    finally:
        srv.shutdown()
        srv.server_close()


def case_macos_probes_endpoint(sb, pkg, bindir, user, py):
    """The same probe on the macOS door, which asks the same question the same way.

    The two installers are separate scripts with their own ask_text, so a fix in one is not
    a fix in the other - and this is the door a Mac user actually runs.
    """
    port, srv = serve_models(["qwen3-14b", "glm-4.6"])
    try:
        inst = sb / "mac-probe"
        fake_venv(inst, py)
        log = sb / "logs" / "mac-probe.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = sandbox_home_env(sb, bindir, log, user,
                               {"TINYCMDR_PYTHON": py, "TINYCMDR_ASK": "1"})
        on_mac = os.uname().sysname == "Darwin"
        args = ["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-start",
                "--no-path", "--python", py, "--label", "com.tinycmdr.probetest",
                "--mattermost-url", "chat.invalid",
                "--token", "0123456789abcdef0123456789abcdef", "--allowed-user", "u1",
                "--install-dir", inst]
        if not on_mac:
            args.append("--no-launchd")
        url = "http://127.0.0.1:%d/v1" % port
        got = run_with_stdin(args, env, pkg, "\n".join(["", "", "", "n", "", url, "2"] + [""] * 8) + "\n")
        written = json.loads((inst / "config.json").read_text(encoding="utf-8"))
        check("the macOS installer probes too, and says what it found",
              "reachable" in got.stdout and "qwen3-14b" in got.stdout,
              f"rc={got.returncode}; tail: {got.stdout[-600:]}{got.stderr[-300:]}")
        check("...and its model id can come from that list by number",
              written["llm"]["model"] == "glm-4.6" and written["llm"]["base_url"] == url,
              f"model={written['llm'].get('model')} url={written['llm'].get('base_url')}")
        check("...and the Mattermost token step is offered even with --token given",
              "Mattermost bot token (input hidden" in (got.stdout + got.stderr),
              (got.stdout + got.stderr)[-500:])
    finally:
        srv.shutdown()
        srv.server_close()


def case_installer_cloud_key(sb, pkg, bindir, user, py):
    """A CLOUD endpoint: the key is asked first, carried on the bearer probe, and lands in
    .env - never config.json.

    The defect this exists for: the installer asked for the URL, probed it with NO key so a
    hosted provider's 401 read as "not reachable", and only then asked for a key it never
    used - which it wrote into config.json's llm.api_key, a file the agent reads into a
    prompt. The stub answers /models only for the right bearer, so a wrong key is a real 401.
    """
    port, srv = serve_models(["cloud-a", "cloud-b"], key="sk-good")
    try:
        inst = sb / "cloud-inst"
        fake_venv(inst, py)
        log = sb / "logs" / "cloud.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = sandbox_home_env(sb, bindir, log, user, extra={"TINYCMDR_ASK": "1"})
        url = "http://127.0.0.1:%d/v1" % port
        # token, telegram, KIND=cloud, key (wrong -> 401), url, key again (right), model
        # NUMBER, then the empty defaults (fallback, egress, confirm).
        answers = "\n".join(["", "n", "2", "sk-bad", url, "sk-good", "1"] + [""] * 8) + "\n"
        got = run_with_stdin(
            ["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
             "--no-deps", "--no-sudoers", "--no-start", "--install-dir", inst],
            env, pkg, answers)
        out = got.stdout + got.stderr
        written = json.loads((inst / "config.json").read_text(encoding="utf-8"))
        env_text = (inst / ".env").read_text(encoding="utf-8")
        check("cloud: a wrong key is named as a KEY refusal, not a dead host",
              "refused that key" in out and "401" in out, out[-800:])
        check("cloud: the bearer probe returns the provider's own model list",
              "reachable" in out and "cloud-a" in out and "cloud-b" in out, out[-800:])
        check("cloud: the chosen model (by NUMBER) and endpoint are in config.json",
              written["llm"]["model"] == "cloud-a"
              and written["llm"]["base_url"] == url,
              f"model={written['llm'].get('model')} url={written['llm'].get('base_url')}")
        check("cloud: the key lands in .env as TINYCMDR_LLM_API_KEY",
              "TINYCMDR_LLM_API_KEY=sk-good" in env_text,
              env_text[:400])
        check("cloud: the key is NEVER in config.json",
              "sk-good" not in json.dumps(written) and "sk-bad" not in json.dumps(written),
              json.dumps(written.get("llm")))
    finally:
        srv.shutdown()
        srv.server_close()


def case_installer_token_and_allowlist_default(sb, pkg, bindir, user, py):
    """The token step is offered even when a token is known, and the allowlist default is
    a plain id.

    Two reported regressions: with a token already known (--token / .env) the installer
    skipped the Mattermost token question entirely, so a reinstall could not change it;
    and the user-id default was proposed as a Python list repr (`['w63fp...']`), which the
    prompt wrapped again into `[['w63fp...']]`.
    """
    inst = sb / "allow-inst"
    fake_venv(inst, py)
    (inst / "config.json").write_text(json.dumps({
        "llm": {"base_url": "http://127.0.0.1:9/v1", "model": "main"},
        "mattermost": {"url": "chat.invalid", "allowed_users": ["u1-fixture-user-id"]},
    }), encoding="utf-8")
    # A .env the host already owns: the installer must REPLACE it (write beside, rename),
    # never truncate it in place - an interrupt or ENOSPC mid-write used to leave the
    # host's only copy of its secrets empty or partial (A-2026-10-08-178).
    (inst / ".env").write_text("TINYCMDR_MODEL_KEY=host-key\n", encoding="utf-8")
    _env_ino = (inst / ".env").stat().st_ino if os.name == "posix" else None
    log = sb / "logs" / "allow.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = sandbox_home_env(sb, bindir, log, user, extra={"TINYCMDR_ASK": "1"})
    # token (Enter keeps --token), MM server (Enter), MM user (Enter), Telegram n, kind, url, model
    answers = "\n".join(["", "", "", "n", "", "http://127.0.0.1:9/v1", "main"] + [""] * 8) + "\n"
    got = run_with_stdin(
        ["bash", pkg / "install" / "install-tinycmdr.sh", "-y", "--mode", "user",
         "--no-deps", "--no-sudoers", "--no-start", "--install-dir", inst,
         "--token", "0123456789abcdef0123456789abcdef", "--mattermost-url", "chat.invalid"],
        env, pkg, answers)
    out = got.stdout + got.stderr
    check("the Mattermost token step is offered even when a token is known",
          "Mattermost bot token (input hidden" in out, out[-700:])
    check("the allowlist default is a plain joined id, not a Python list repr",
          "u1-fixture-user-id" in out and "['" not in out and "[[" not in out,
          out[-700:])
    check("a re-run replaces .env by rename, never truncating the host's copy in place",
          _env_ino is not None and (inst / ".env").stat().st_ino != _env_ino,
          "the installer rewrote .env in place (write_text), so an interrupt could "
          "empty it")
    check("...and leaves no staging copy behind",
          not list(inst.glob(".env.new-*")),
          [p.name for p in inst.glob(".env.new-*")])


def case_macos_cloud_key(sb, pkg, bindir, user, py):
    """The same cloud conversation on the macOS door, whose .env writer is its own script."""
    port, srv = serve_models(["mac-a", "mac-b"], key="sk-good")
    try:
        inst = sb / "mac-cloud"
        fake_venv(inst, py)
        log = sb / "logs" / "mac-cloud.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        env = sandbox_home_env(sb, bindir, log, user,
                               {"TINYCMDR_PYTHON": py, "TINYCMDR_ASK": "1"})
        args = ["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y", "--no-start",
                "--no-path", "--python", py, "--label", "com.tinycmdr.cloudtest",
                "--mattermost-url", "chat.invalid",
                "--token", "0123456789abcdef0123456789abcdef", "--allowed-user", "u1",
                "--install-dir", inst]
        if os.uname().sysname != "Darwin":
            args.append("--no-launchd")
        url = "http://127.0.0.1:%d/v1" % port
        # MM server, MM user id, telegram, KIND=cloud, key (wrong), url, key (right), model
        answers = "\n".join(["", "", "", "n", "2", "sk-bad", url, "sk-good", "2"] + [""] * 8) + "\n"
        got = run_with_stdin(args, env, pkg, answers)
        out = got.stdout + got.stderr
        written = json.loads((inst / "config.json").read_text(encoding="utf-8"))
        env_text = (inst / ".env").read_text(encoding="utf-8")
        check("cloud (macOS): the key is refused by name and re-asked",
              "refused that key" in out and "mac-a" in out, out[-700:])
        check("cloud (macOS): the model NUMBER lands in config.json",
              written["llm"]["model"] == "mac-b" and written["llm"]["base_url"] == url,
              (written["llm"].get("model"), written["llm"].get("base_url")))
        check("cloud (macOS): the key is .env's TINYCMDR_LLM_API_KEY, not config.json's",
              "TINYCMDR_LLM_API_KEY=sk-good" in env_text
              and "api_key" not in written["llm"],
              (env_text[-160:], written["llm"]))
    finally:
        srv.shutdown()
        srv.server_close()


def case_lan_reachability(sb, pkg, bindir, user, py):
    """The page's LAN answer COMPLETES: a wizard re-run keeps a kept 0.0.0.0 bind
    (all-Enter means the question's default is the bind the config has), and the
    firewall step sits in the closing summary - the allow commands on a Mac whose
    firewall is ON, and the ufw line where the reader ends up on Linux. The elevated
    branches (root's ufw/firewalld run, Administrator's firewall rule) are pinned by
    shape at the end of main(): a suite cannot become root without lying to the
    installer about who is running it."""
    log = sb / "logs" / "lan.log"
    log.parent.mkdir(parents=True, exist_ok=True)

    def stage_kept_install(path, port):
        fake_venv(path, py)
        (path / "config.json").write_text(json.dumps({
            "web": {"enabled": True, "host": "0.0.0.0", "port": port},
            "agent": {"bot_name": "lan"},
            "llm": {"base_url": "http://127.0.0.1:1/v1", "model": "main",
                    "api_key": "none"},
        }, indent=1), encoding="utf-8")

    # -- Linux: the wizard re-run keeps the bind, and a live ufw is acted on ---------
    lanbin = sb / "lan-bin"
    shutil.copytree(bindir, lanbin)
    ufw_log = sb / "ufw-calls"
    (lanbin / "ufw").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  status*) echo "Status: active" ;;\n'
        '  allow*) echo "$*" >> "' + str(ufw_log) + '" ;;\n'
        'esac\nexit 0\n', encoding="utf-8")
    (lanbin / "ufw").chmod(0o755)
    lin = sb / "lan-lin"
    port_l = free_port()
    stage_kept_install(lin, port_l)
    lin_env = sandbox_home_env(sb, lanbin, log, user,
                               {"TINYCMDR_PYTHON": py, "TINYCMDR_ASK": "1"})
    got = subprocess.run([str(x) for x in (
        "bash", pkg / "install" / "install-tinycmdr.sh", "--mode", "user",
        "--no-deps", "--no-sudoers", "--no-start", "--mattermost-url", "chat.invalid",
        "--token", "0123456789abcdef0123456789abcdef", "--install-dir", lin)],
        env=lin_env, cwd=str(pkg), text=True, capture_output=True,
        input="\n" * 8, timeout=300)
    out = got.stdout + got.stderr
    check("the Linux wizard re-run exits 0", got.returncode == 0,
          f"rc={got.returncode}; {out[-300:]}")
    conf = json.loads((lin / "config.json").read_text(encoding="utf-8"))
    check("all-Enter keeps the kept 0.0.0.0 page bind on Linux",
          (conf.get("web") or {}).get("host") == "0.0.0.0",
          f"web.host is {(conf.get('web') or {}).get('host')!r}")
    # ...and every line that NAMES the port names the box's own, not the flag default:
    # the firewall rule and the printed URL went to 8790 while this box served another
    # port (reported 2026-10-10).
    check("the Linux lines name the KEPT port, never the default",
          ("0.0.0.0:%d" % port_l) in out and ("0.0.0.0:8790") not in out,
          out[-300:])
    if os.geteuid() == 0:
        # The gate's container runs as root: the run OPENED the port itself.
        check("root: a live ufw is opened by the run (the stub was called)",
              ufw_log.exists()
              and ("allow %d/tcp" % port_l) in ufw_log.read_text(encoding="utf-8"),
              "ufw calls: " + (ufw_log.read_text(encoding="utf-8")
                               if ufw_log.exists() else "(none)"))
    else:
        _sum = out.find("tinycmdr is installed.")
        check("a live ufw is named where the reader ends up, with the exact command",
              _sum != -1 and _sum < out.find("ufw is active")
              and ("sudo ufw allow %d/tcp" % port_l) in out[_sum:], out[-260:])

    # -- macOS: same keep, and the firewall allow sits in the closing summary --------
    on_mac = os.uname().sysname == "Darwin"
    mac = sb / "lan-mac"
    port_m = free_port()
    stage_kept_install(mac, port_m)
    mac_env = sandbox_home_env(sb, bindir, log, user,
                               {"TINYCMDR_PYTHON": py, "TINYCMDR_ASK": "1"})
    mac_args = ["bash", pkg / "install" / "install-tinycmdr-macos.sh", "--no-start",
                "--no-path", "--python", py, "--label", "com.tinycmdr.lan",
                "--install-dir", mac]
    if not on_mac:
        mac_args.insert(3, "--no-launchd")
    got = subprocess.run([str(x) for x in mac_args], env=mac_env, cwd=str(pkg),
                         text=True, capture_output=True, input="\n" * 8, timeout=300)
    out = got.stdout + got.stderr
    check("the macOS wizard re-run exits 0", got.returncode == 0,
          f"rc={got.returncode}; {out[-300:]}")
    conf = json.loads((mac / "config.json").read_text(encoding="utf-8"))
    check("all-Enter keeps the kept 0.0.0.0 page bind on macOS",
          (conf.get("web") or {}).get("host") == "0.0.0.0",
          f"web.host is {(conf.get('web') or {}).get('host')!r}")
    check("the macOS lines name the KEPT port, never the default",
          ("0.0.0.0:%d" % port_m) in out and ("0.0.0.0:8790") not in out,
          out[-300:])
    if on_mac:
        st = subprocess.run(["/usr/libexec/ApplicationFirewall/socketfilterfw",
                             "--getglobalstate"], capture_output=True, text=True)
        if "enabled" in (st.stdout + st.stderr).lower() and os.geteuid() != 0:
            tail = out[out.rfind("=== done"):]
            check("the macOS firewall allow is offered in the closing summary",
                  "Open the macOS firewall for the page now" in tail, tail[-260:])
            check("...and the closing commands name the install's own interpreter",
                  "socketfilterfw --add" in tail and "--unblockapp" in tail
                  and "venv/bin/python" in tail, tail[-260:])
        else:
            print("SKIP the macOS firewall-text half: firewall off, root, or not a Mac")
    else:
        print("SKIP the macOS firewall-text half: not a Mac")

    # -- the page is PROBED after the agent loads ---------------------------------
    # Nothing ever LOOKED at the page a fresh install claims to serve: the closing line
    # printed a URL either way (reported 2026-10-10). Two sandbox runs: a curl stub
    # (this bindir only) that answers, and the real curl against a free port - and
    # `sleep` is a no-op stub here, so the dark run's 15 attempts are instant.
    # Darwin only: on any other host this installer refuses without --no-launchd (it is
    # a macOS artifact), so there is no agent load and no probe to grade - the macOS CI
    # job runs this half for real.
    if on_mac:
        # the closing page line carries a REAL address when this box has one - a
        # placeholder in the middle of an install report is not a URL
        _tail = out[out.rfind("=== done"):]
        if plan_lan_ips():
            check("the macOS closing page line names a real address and the box's own port",
                  re.search(r"http://\d+\.\d+\.\d+\.\d+:%d" % port_m, _tail) is not None,
                  _tail[-300:])
        else:
            check("the macOS closing page line falls back to the placeholder with no address",
                  ("<this-host>:%d" % port_m) in _tail, _tail[-300:])

        okbin = sb / "lan-curl-ok"
        shutil.copytree(bindir, okbin)
        (okbin / "curl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (okbin / "curl").chmod(0o755)
        mac_up = sb / "lan-mac-up"
        stage_kept_install(mac_up, port_m)
        got = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y",
                   "--no-path", "--python", py, "--label", "com.tinycmdr.lanup",
                   "--install-dir", mac_up],
                  sandbox_home_env(sb, okbin, log, user, {"TINYCMDR_PYTHON": py}), pkg)
        out = got.stdout + got.stderr
        check("a page that answers: the install reports it, naming the running port",
              got.returncode == 0
              and ("answering now on http://127.0.0.1:%d" % port_m) in out,
              out[-400:])

        mac_down = sb / "lan-mac-down"
        stage_kept_install(mac_down, port_m)
        got = run(["bash", pkg / "install" / "install-tinycmdr-macos.sh", "-y",
                   "--no-path", "--python", py, "--label", "com.tinycmdr.landown",
                   "--install-dir", mac_down],
                  sandbox_home_env(sb, bindir, log, user, {"TINYCMDR_PYTHON": py}), pkg)
        out = got.stdout + got.stderr
        check("a page that does not answer: the install SAYS so and names the log",
              got.returncode == 0
              and ("NOT answering on http://127.0.0.1:%d" % port_m) in out
              and "tinycmdr.log" in out, out[-500:])
    else:
        print("SKIP the macOS page-probe half: this host is not a Mac (the installer "
              "refuses without --no-launchd here, so there is no start path to probe); "
              "the macos CI job grades it")
    return lin


def main():
    if os.name != "posix":
        # This suite drives the UNIX installer under bash and inspects systemd semantics and
        # an AF_UNIX session bus. Windows has neither, and the Windows installer has its own
        # suite (test_installer_windows.py). 77 is this tree's "could not grade the subject on
        # this host", the same answer it gives when no acceptable interpreter is present - and
        # the runner counts a skip as red on purpose, so this cannot hide. The tier file
        # declares it not_applicable for the same reason: in a graded tier this one skip
        # turned the Windows job red on every run (measured 2026-10-12).
        print("SKIP Windows: this suite grades the Unix installer (bash + systemd + AF_UNIX); "
              "test_installer_windows.py covers the Windows one")
        return 77
    py = interpreter()
    if not py:
        # 77 is this tree's "could not grade the subject on this host": a box with only
        # 3.13 (or only 3.9) has no interpreter the installers will accept, so there is
        # nothing here to assert against - and the runner counts a skip as red.
        print("SKIP no Python 3.10-3.12 on this host: the installers refuse anything else, "
              "so this suite cannot grade them (install python3.12, or set "
              "TINYCMDR_TEST_PYTHON to one)")
        return 77
    print(f"interpreter: {py}")
    sandbox_home_env.py = py
    user = os.environ.get("USER") or "tester"
    sb = pathlib.Path(tempfile.mkdtemp(prefix="tinycmdr-insttest-"))
    try:
        home = sb / "home"
        home.mkdir(parents=True, exist_ok=True)
        bindir = write_stubs(sb / "bin", user, home)
        make_bus(sb)
        pkg = package_tree(sb / "pkg")
        case_linux_user_mode(sb, pkg, bindir, user, py)
        case_linux_chown_fallback(sb, pkg, bindir, user, py)
        lin_nolane = case_linux_no_chat_token(sb, pkg, bindir, user, py)
        case_linux_uninstall(sb, pkg, bindir, user, py, lin_nolane)
        case_linux_secrets_lane(sb, package_tree(sb / "pkg-lane"), bindir, user, py)
        case_linux_secrets_file(sb, pkg, bindir, user, py)
        mac_inst = case_macos_install(sb, pkg, bindir, user, py)
        case_macos_uninstall(sb, pkg, bindir, user, py, mac_inst)
        case_macos_secrets_lane(sb, pkg, bindir, user, py)
        case_help_and_footer(sb, pkg, bindir, user, py)
        case_download_sums(sb, pkg, bindir, user, py)
        case_install_sh_reports_failure(sb, pkg, bindir, user, py)
        case_archive_and_python(sb, pkg, bindir, user, py)
        case_installer_probes_endpoint(sb, pkg, bindir, user, py)
        case_macos_probes_endpoint(sb, pkg, bindir, user, py)
        case_installer_cloud_key(sb, pkg, bindir, user, py)
        case_macos_cloud_key(sb, pkg, bindir, user, py)
        case_installer_token_and_allowlist_default(sb, pkg, bindir, user, py)
        case_linux_without_systemd(sb, pkg, bindir, user, py)
        case_web_port_validation(sb, pkg, bindir, user, py)
        case_lan_reachability(sb, pkg, bindir, user, py)
    finally:
        shutil.rmtree(sb, ignore_errors=True)
    print("\n== a re-run over a configured install keeps it, and asks once ==")
    _sh = (BASE / "install" / "install-tinycmdr.sh").read_text(encoding="utf-8")
    check("the question list is gated on the keep answer",
          "Keep the existing configuration?" in _sh and "ASK_Q=0" in _sh,
          "a configured reinstall walked the whole wizard and read as a reset")
    check("a configured re-run is detected from config.json + a token in .env",
          "this install is already configured" in _sh)
    print("\n== the web-search step takes a provider of your own ==")
    for _label, _path in (("Linux", BASE / "install" / "install-tinycmdr.sh"),
                          ("macOS", BASE / "install" / "install-tinycmdr-macos.sh")):
        _src = _path.read_text(encoding="utf-8")
        check("%s: the web-search step is a menu, not one yes/no" % _label,
              "4) add your own provider now" in _src
              and "keep search on this machine only" in _src,
              "one question was the only option")
        check("%s: the add asks url, key and label, then offers another" % _label,
              "provider url" in _src and "API key (Enter = none)" in _src
              and "Add another entry?" in _src)
        check("%s: tavily is GONE - no built-in option, no prompt line, no key name" % _label,
              "tavily" not in _src.lower())
        check("%s: the provider rows reach config.json, this run's first" % _label,
              "SEARCH_SPECS" in _src and '_search["providers"] = _rows' in _src)
        check("%s: a typed key goes to .env, and only its NAME reaches config" % _label,
              "SEARCH_ENV_LINES" in _src and "TINYCMDR_SEARCH${_sn}_API_KEY" in _src)
    print("\n== the LAN answer completes: the elevated branches, pinned by shape ==")
    _lmac = (BASE / "install" / "install-tinycmdr-macos.sh").read_text(encoding="utf-8")
    _llin = (BASE / "install" / "install-tinycmdr.sh").read_text(encoding="utf-8")
    for _label, _src in (("macOS", _lmac), ("Linux", _llin)):
        check("%s: the reachability question defaults to the bind the config has"
              % _label,
              "_cur_host" in _src and "_dflt=y" in _src
              and 'get("host") or ""' in _src,
              "a redo can still silently reset a kept 0.0.0.0 bind")
    check("macOS: a root run opens the allow itself",
          'if [ "$(id -u)" = 0 ]; then' in _lmac
          and 'socketfilterfw --add "$_fw_py"' in _lmac)
    check("Linux: a root run opens ufw and firewalld itself",
          'ufw allow "${WEB_PORT}/tcp"' in _llin
          and 'firewall-cmd --permanent --add-port="${WEB_PORT}/tcp"' in _llin)
    check("Linux: a non-root run can still SEE an active ufw (the conf fallback)",
          "/etc/ufw/ufw.conf" in _llin and "ENABLED=yes" in _llin)
    for _label, _src in (("macOS", _lmac), ("Linux", _llin)):
        check("%s: supports --skip-computer-use and installs cua-driver by default" % _label,
              "--skip-computer-use" in _src
              and "tools/computer_use.py" in _src
              and "Install computer-use desktop driver" in _src)
    check("macOS: offers install-time CuaDriver.app permissions grant",
          "tools/computer_use.py\" permissions" in _lmac
          and "Accessibility + Screen Recording" in _lmac)
    print()
    if FAILS:
        print(f"{len(FAILS)} check(s) failed:")
        for f in FAILS:
            print(f"  - {f}")
        return 1
    print("all installer checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
