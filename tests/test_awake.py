"""Checks that run without a desktop: syntax, versions, time parsing, safe commands, install/uninstall.
Linux tests run on Linux, macOS tests on macOS (CI runs both)."""
import ast
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LINUX = REPO / "linux" / "awake"
MAC = REPO / "awake"
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="Linux version")
mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS version")


def awake_env(home, extra=None):
    # AWAKE_*: never read the real /etc or /sys (a lid setting or a loaded vkms driver would change the output).
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               AWAKE_LID_CONF=str(home / "awake-lid.conf"),
               AWAKE_VD_BOOT=str(home / "modules-load.d" / "awake-vdisplay.conf"),
               AWAKE_VKMS=str(home / "sys-module-vkms"), AWAKE_DRM=str(home / "sys-class-drm"),
               AWAKE_MODULES=str(home / "lib-modules"),
               AWAKE_MANAGED_DIR=str(home / "managed"))
    env.update(extra or {})
    return env


def guard_launchctl(home, path):
    """HOME is fake in tests, but launchd labels are global: without this, a test could unload the
    real agent. A test's own fake launchctl (earlier on PATH) still wins."""
    guard = Path(home) / "guardbin"
    guard.mkdir(exist_ok=True)
    (guard / "launchctl").write_text("#!/bin/sh\nexit 1\n")
    (guard / "launchctl").chmod(0o755)
    parts = path.split(os.pathsep)
    at = next((i for i, p in enumerate(parts) if p in ("/bin", "/usr/bin")), len(parts))
    return os.pathsep.join(parts[:at] + [str(guard)] + parts[at:])


def run(cmd, home, **kw):
    env = awake_env(home, kw.pop("env", {}))
    if sys.platform == "darwin":
        env["PATH"] = guard_launchctl(home, env["PATH"])
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, env=env, timeout=60, **kw)


def script_version(path):
    return re.search(r"^VERSION=(\S+)", path.read_text(), re.M).group(1)


def pinned_ref(path):
    return re.search(r"^\s*local REF=(\S+)", path.read_text(), re.M).group(1)


def linux_funcs(home, body):
    """Run `body` in bash with the Linux script's time functions loaded."""
    text = LINUX.read_text()
    funcs = text[text.index("now() {"):text.index("# The keep-awake, jiggle and agent parts")]
    return run(["bash", "-c", funcs + "\n" + body], home)


def helper_source():
    text = LINUX.read_text()
    start = text.index("cat <<'PY'\n", text.index("helper_py() {")) + len("cat <<'PY'\n")
    return text[start:text.index("\nPY\n", start)]


# ---- both platforms ----
def test_formula_pins_a_release():
    formula = (REPO / "Formula" / "awake.rb").read_text()
    assert re.search(r'tag:\s+"v\d+\.\d+\.\d+"', formula)
    assert re.search(r'revision:\s+"[0-9a-f]{40}"', formula)


def test_installers_pin_the_script_version():
    assert pinned_ref(REPO / "install.sh") == "v" + script_version(MAC)
    assert pinned_ref(REPO / "linux" / "install.sh") == "v" + script_version(LINUX)


def test_both_versions_match():
    assert script_version(MAC) == script_version(LINUX)


# ---- Linux ----
@linux_only
@pytest.mark.parametrize("path", ["linux/awake", "linux/install.sh"])
def test_linux_syntax(path, tmp_path):
    assert run(["bash", "-n", REPO / path], tmp_path).returncode == 0


@linux_only
def test_linux_helper_is_valid_python():
    ast.parse(helper_source())


@linux_only
def test_linux_version_and_help(tmp_path):
    r = run([LINUX, "--version"], tmp_path)
    assert r.stdout.strip() == f"awake {script_version(LINUX)} (Linux)"
    r = run([LINUX, "help"], tmp_path)
    assert r.returncode == 0 and "awake jiggle" in r.stdout and "awake agent" in r.stdout


@linux_only
def test_linux_status_off_and_unknown_command(tmp_path):
    r = run([LINUX, "status"], tmp_path)
    assert r.stdout.strip() == "OFF" and r.returncode == 0   # 0 also when jiggle is off
    r = run([LINUX, "2x"], tmp_path)
    assert r.returncode == 1 and "unknown command or time" in r.stdout
    r = run([LINUX, "until", "5"], tmp_path)
    assert r.returncode == 1 and "bad time" in r.stdout
    assert not (tmp_path / ".awake" / "pid").exists()


@linux_only
@pytest.mark.parametrize("text,secs", [
    ("90", 90), ("45s", 45), ("30m", 1800), ("2h", 7200), ("1h30m", 5400), ("08", 8),
    ("0", None), ("abc", None), ("2x", None), ("1h30", None), ("9999999999", None), ("366d", None), ("", None),
])
def test_linux_parse_dur(text, secs, tmp_path):
    r = linux_funcs(tmp_path, f'parse_dur "{text}"')
    if secs is None:
        assert r.returncode != 0 and r.stdout == ""
    else:
        assert r.returncode == 0 and int(r.stdout) == secs


@linux_only
@pytest.mark.parametrize("text,ok", [
    ("5pm", True), ("5:30 pm", True), ("17:30", True), ("17", True), ("0:00", True), ("12am", True), ("12PM", True),
    ("5", False), ("13pm", False), ("24:00", False), ("9:5", False), ("5:60pm", False), ("noon", False),
])
def test_linux_parse_until(text, ok, tmp_path):
    r = linux_funcs(tmp_path, f'parse_until "{text}" && echo $REPLY')
    if ok:
        assert r.returncode == 0 and 0 < int(r.stdout) <= 86400 + 3600
    else:
        assert r.returncode != 0


@linux_only
def test_linux_until_times_agree(tmp_path):
    r = linux_funcs(tmp_path, 'parse_until 5:30pm; a=$REPLY; parse_until 17:30; echo $(( a - REPLY ))')
    assert abs(int(r.stdout)) <= 1


@linux_only
def test_linux_glide_stays_nearby_and_never_clicks():
    ns = {}
    exec(helper_source().split("\ncmd, a = sys.argv[1]")[0], ns)

    class FakeMouse:
        def __init__(self): self.moves = []
        def move(self, dx, dy): self.moves.append((dx, dy))

    for _ in range(20):
        m = FakeMouse()
        ns["glide"](m)
        x, y = sum(d[0] for d in m.moves), sum(d[1] for d in m.moves)
        assert 30 <= (x * x + y * y) ** 0.5 <= 260
        assert max(max(abs(a), abs(b)) for a, b in m.moves) <= 60


@linux_only
def test_linux_agent_cosmic_saves_and_restores(tmp_path):
    conf = tmp_path / ".config" / "cosmic" / "com.system76.CosmicIdle" / "v1"
    conf.mkdir(parents=True)
    setting = conf / "suspend_on_ac_time"
    saved = tmp_path / ".awake" / "agent.saved"
    saved.parent.mkdir()
    # A saved value selects the COSMIC method even where COSMIC is not running (CI).
    setting.write_text("Some(7200000)")
    saved.write_text("Some(7200000)")
    r = run([LINUX, "agent"], tmp_path)
    assert r.returncode == 0 and "agent mode: ON" in r.stdout
    assert setting.read_text() == "None" and saved.read_text() == "Some(7200000)"
    assert "agent mode: ON" in run([LINUX, "status"], tmp_path).stdout
    r = run([LINUX, "agent", "off"], tmp_path)
    assert r.returncode == 0 and setting.read_text() == "Some(7200000)" and not saved.exists()


@linux_only
def test_linux_agent_keeps_a_setting_changed_meanwhile(tmp_path):
    conf = tmp_path / ".config" / "cosmic" / "com.system76.CosmicIdle" / "v1"
    conf.mkdir(parents=True)
    setting = conf / "suspend_on_ac_time"
    saved = tmp_path / ".awake" / "agent.saved"
    saved.parent.mkdir()
    saved.write_text("unset")
    setting.write_text("Some(600000)")   # changed in Settings after agent mode was turned on
    assert "changed since" in run([LINUX, "agent", "status"], tmp_path).stdout
    run([LINUX, "agent", "off"], tmp_path)
    assert setting.read_text() == "Some(600000)" and not saved.exists()


@linux_only
def test_linux_agent_restores_system_default(tmp_path):
    conf = tmp_path / ".config" / "cosmic" / "com.system76.CosmicIdle" / "v1"
    conf.mkdir(parents=True)
    setting = conf / "suspend_on_ac_time"
    saved = tmp_path / ".awake" / "agent.saved"
    saved.parent.mkdir()
    saved.write_text("unset")
    setting.write_text("None")
    run([LINUX, "agent", "off"], tmp_path)
    assert not setting.exists() and not saved.exists()


@linux_only
def test_linux_install_and_uninstall(tmp_path):
    bashrc = tmp_path / ".bashrc"
    bashrc.write_text("export FOO=1")
    path = "/usr/bin:/bin"
    installer = REPO / "linux" / "install.sh"
    for _ in range(2):   # a second install must not stack PATH lines
        r = run([installer, "-y"], tmp_path, env={"PATH": path, "SHELL": "/bin/bash"})
        assert r.returncode == 0, r.stdout + r.stderr
    installed = tmp_path / ".local" / "bin" / "awake"
    assert installed.read_text() == LINUX.read_text() and os.access(installed, os.X_OK)
    assert bashrc.read_text().count("# added by awake") == 1
    (tmp_path / "awake-lid.conf").write_text("[Login]\n")   # a lid setting from 'awake clamshell' stays
    vd_boot = tmp_path / "modules-load.d" / "awake-vdisplay.conf"   # and so does the virtual display setting
    vd_boot.parent.mkdir()
    vd_boot.write_text("vkms\n")
    entry = tmp_path / ".config" / "autostart" / "awake-on.desktop"   # keep-awake's login entry goes
    entry.parent.mkdir(parents=True)
    entry.write_text("[Desktop Entry]\n")
    (tmp_path / ".awake").mkdir(exist_ok=True)
    (tmp_path / ".awake" / "on.boot").write_text("0\n")
    r = run([installed, "uninstall", "-y"], tmp_path, env={"PATH": path})
    assert r.returncode == 0, r.stdout + r.stderr
    assert not entry.exists()
    assert "keep your lid setting" in r.stdout and (tmp_path / "awake-lid.conf").exists()
    assert "keep the virtual display setting" in r.stdout and vd_boot.exists()
    assert not installed.exists() and not (tmp_path / ".awake").exists()
    assert bashrc.read_text().strip() == "export FOO=1"


# ---- Linux keep-awake after a restart ----
FAKE_PY = r"""#!/bin/sh
# python3 -I -c CODE ARGS: awake's PyGObject check passes, and "hold" runs a stand-in helper
[ "$1" = -I ] && shift
[ "$1" = -c ] && shift 2
[ "$1" = hold ] || exit 0
shift
echo "hold $*" >> "@LOG@"
exec "@BIN@/awake-hold" "$@"
"""
FAKE_HOLD = r"""#!/bin/sh
# Stands in for awake's helper, under the same process name: kind pidf untilf end errf heldf [wait]
if [ -n "$FAKE_HOLD_FAILS" ]; then echo "nothing accepted a keep-awake request" > "$5"; exit 1; fi
trap 'kill $! 2>/dev/null; [ "$(cat "$2" 2>/dev/null)" = $$ ] && rm -f "$2" "$3" "$6"; exit 0' TERM INT
if [ -n "$7" ] && [ -n "$FAKE_HOLD_WAIT" ]; then   # at login, the desktop isn't up yet
  sleep "$FAKE_HOLD_WAIT" &
  wait
fi
echo "screen:freedesktop sleep:logind" > "$6"
echo $$ > "$2"
sleep 300 &
wait
"""


@pytest.fixture
def fake_helper(tmp_path):
    """A python3 whose keep-awake helper only pretends: nothing asks the real desktop for anything."""
    fake = tmp_path / "fakepy"
    fake.mkdir()
    log = tmp_path / "hold.log"
    (fake / "python3").write_text(FAKE_PY.replace("@LOG@", str(log)).replace("@BIN@", str(fake)))
    (fake / "awake-hold").write_text(FAKE_HOLD)
    for f in fake.iterdir():
        f.chmod(0o755)
    env = {"PATH": "%s:%s" % (fake, os.environ["PATH"])}
    yield env, log
    run([LINUX, "off"], tmp_path, env=env)   # stop a stand-in a failed test left running


def wait_for(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def holds(log):
    return log.read_text().splitlines() if log.exists() else []


def restart(home):
    """What a restart does to keep-awake: its helper is stopped (and removes its pid file)."""
    pidf = home / ".awake" / "pid"
    os.kill(int(pidf.read_text()), signal.SIGTERM)
    assert wait_for(lambda: not pidf.exists())


def log_in(home, env):
    """Log in: run the command of awake's login entry, as the desktop does."""
    entry = (home / ".config" / "autostart" / "awake-on.desktop").read_text()
    cmd = [ln[5:] for ln in entry.splitlines() if ln.startswith("Exec=")][0].split()
    return subprocess.Popen(cmd, env=awake_env(home, env), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def status(home, env):
    return run([LINUX, "status"], home, env=env).stdout


@linux_only
def test_linux_on_comes_back_after_a_restart(tmp_path, fake_helper):
    env, log = fake_helper
    entry, boot = tmp_path / ".config" / "autostart" / "awake-on.desktop", tmp_path / ".awake" / "on.boot"
    r = run([LINUX, "on"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout == "awake: ON until you run 'awake off' (screen kept on, no auto-lock or sleep, also after restarts)\n"
    assert "Exec=%s _resume\n" % LINUX in entry.read_text() and boot.read_text() == "0\n"
    assert status(tmp_path, env) == "ON (screen kept on, no auto-lock or sleep, also after restarts)\n"
    restart(tmp_path)
    assert status(tmp_path, env) == "OFF (it turns back on at your next login; 'awake off' stops that)\n"
    login = log_in(tmp_path, env)
    try:
        assert wait_for(lambda: status(tmp_path, env).startswith("ON"))
        assert status(tmp_path, env) == "ON (screen kept on, no auto-lock or sleep, also after restarts)\n"
        assert int((tmp_path / ".awake" / "pid").read_text()) == login.pid   # the entry's own process holds it
        args = holds(log)[-1].split()
        assert args[1] == "display" and args[4] == "0" and args[-1] == "60"   # no timer; waits for the desktop
        r = run([LINUX, "_resume"], tmp_path, env=env)   # a second login entry run while it's on: nothing new
        assert r.returncode == 0 and len(holds(log)) == 2
    finally:
        r = run([LINUX, "off"], tmp_path, env=env)
        login.wait(5)
    assert r.stdout.startswith("awake: OFF") and not entry.exists() and not boot.exists()
    assert status(tmp_path, env) == "OFF\n"


@linux_only
def test_linux_timed_on_comes_back_only_until_its_end(tmp_path, fake_helper):
    env, log = fake_helper
    entry, boot = tmp_path / ".config" / "autostart" / "awake-on.desktop", tmp_path / ".awake" / "on.boot"
    r = run([LINUX, "2h"], tmp_path, env=env)
    assert r.returncode == 0 and r.stdout.endswith("(screen kept on, no auto-lock or sleep, also after restarts)\n"), r.stdout
    end = int(boot.read_text())
    assert abs(end - (time.time() + 7200)) < 30
    assert "left (until" in status(tmp_path, env) and "also after restarts" in status(tmp_path, env)
    restart(tmp_path)
    login = log_in(tmp_path, env)   # logged in again before the end: on until the same time
    try:
        assert wait_for(lambda: status(tmp_path, env).startswith("ON"))
        assert (tmp_path / ".awake" / "until").read_text().strip() == str(end) and holds(log)[-1].split()[4] == str(end)
        restart(tmp_path)
    finally:
        login.wait(5)
    boot.write_text("%d\n" % (time.time() - 60))   # logged in again after the end: stays off, entry removed
    assert status(tmp_path, env) == "OFF\n"
    r = run([LINUX, "_resume"], tmp_path, env=env)
    assert r.returncode == 0 and len(holds(log)) == 2
    assert not entry.exists() and not boot.exists() and status(tmp_path, env) == "OFF\n"


@linux_only
def test_linux_on_again_makes_a_running_one_come_back(tmp_path, fake_helper):
    # Turned on by a version that didn't come back after restarts: 'awake on' again adds the login
    # entry, and keeps the timer it has.
    env, log = fake_helper
    entry, boot = tmp_path / ".config" / "autostart" / "awake-on.desktop", tmp_path / ".awake" / "on.boot"
    run([LINUX, "1h"], tmp_path, env=env)
    end = boot.read_text()
    entry.unlink()
    boot.unlink()
    assert status(tmp_path, env).endswith("(screen kept on, no auto-lock or sleep)\n")
    r = run([LINUX, "on"], tmp_path, env=env)
    assert r.stdout == "awake: already on\n" and entry.exists() and boot.read_text() == end, r.stdout
    assert len(holds(log)) == 1


@linux_only
def test_linux_toggle_and_all_off_remove_the_login_entry(tmp_path, fake_helper):
    env, log = fake_helper
    entry = tmp_path / ".config" / "autostart" / "awake-on.desktop"
    run([LINUX, "toggle"], tmp_path, env=env)
    assert entry.exists()
    run([LINUX, "toggle"], tmp_path, env=env)
    assert not entry.exists()
    run([LINUX, "on"], tmp_path, env=env)
    run([LINUX, "all", "off"], tmp_path, env=env)
    assert not entry.exists() and status(tmp_path, env) == "OFF\n"


@linux_only
def test_linux_off_while_logging_in_keeps_it_off(tmp_path, fake_helper):
    # At login the helper waits for the desktop; status shows it on meanwhile, and 'awake off' then
    # stops it for good.
    env, log = fake_helper
    entry = tmp_path / ".config" / "autostart" / "awake-on.desktop"
    run([LINUX, "on"], tmp_path, env=env)
    restart(tmp_path)
    login = log_in(tmp_path, dict(env, FAKE_HOLD_WAIT="3"))
    try:
        assert wait_for(lambda: status(tmp_path, env).startswith("ON"), 2)   # before the helper writes anything
        assert not (tmp_path / ".awake" / "held").exists()
        r = run([LINUX, "off"], tmp_path, env=env)
        assert r.stdout.startswith("awake: OFF") and login.wait(5) is not None
    finally:
        if login.poll() is None:
            login.kill()
    time.sleep(0.5)
    assert status(tmp_path, env) == "OFF\n" and not entry.exists()
    assert not (tmp_path / ".awake" / "pid").exists()


@linux_only
def test_linux_off_just_before_the_login_entry_runs_keeps_it_off(tmp_path, fake_helper):
    # The login entry starts while another awake command holds the lock, and that command is
    # 'awake off': once the entry gets the lock it must see that and stay off.
    env, log = fake_helper
    entry, boot = tmp_path / ".config" / "autostart" / "awake-on.desktop", tmp_path / ".awake" / "on.boot"
    run([LINUX, "on"], tmp_path, env=env)
    restart(tmp_path)
    lock = tmp_path / ".awake" / "lock"
    lock.mkdir()
    login = log_in(tmp_path, env)
    try:
        time.sleep(0.5)
        boot.unlink()   # what 'awake off' does while it holds the lock
        entry.unlink()
        lock.rmdir()
        assert login.wait(10) == 0
    finally:
        if login.poll() is None:
            login.kill()
    assert status(tmp_path, env) == "OFF\n" and len(holds(log)) == 1


@linux_only
def test_linux_entry_turned_off_in_startup_apps_stays_off(tmp_path, fake_helper):
    env, log = fake_helper
    entry = tmp_path / ".config" / "autostart" / "awake-on.desktop"
    run([LINUX, "on"], tmp_path, env=env)
    entry.write_text(entry.read_text() + "Hidden=true\n")   # what startup-apps settings write
    assert status(tmp_path, env) == "ON (screen kept on, no auto-lock or sleep)\n"
    run([LINUX, "on"], tmp_path, env=env)   # awake on again doesn't turn it back on
    assert "Hidden=true\n" in entry.read_text() and "after restarts" not in status(tmp_path, env)


@linux_only
@pytest.mark.parametrize("how", ["space in the path", "not executable"])
def test_linux_on_from_an_odd_path_still_turns_on(tmp_path, fake_helper, how):
    env, log = fake_helper
    odd = tmp_path / ("my bin" if how == "space in the path" else "bin") / "awake"
    odd.parent.mkdir()   # a space can't go into the entry's Exec line safely; a plain file can't run
    shutil.copy(LINUX, odd)
    if how == "not executable":
        odd.chmod(0o644)
    r = run((["bash"] if how == "not executable" else []) + [odd, "on"], tmp_path, env=env)
    assert r.returncode == 0 and "won't come back after a restart" in r.stdout, r.stdout
    assert r.stdout.endswith("(screen kept on, no auto-lock or sleep)\n")
    assert not (tmp_path / ".config" / "autostart" / "awake-on.desktop").exists()
    assert not (tmp_path / ".awake" / "on.boot").exists()
    assert status(tmp_path, env) == "ON (screen kept on, no auto-lock or sleep)\n"


@linux_only
def test_linux_on_that_fails_adds_no_login_entry(tmp_path, fake_helper):
    env, log = fake_helper
    r = run([LINUX, "on"], tmp_path, env=dict(env, FAKE_HOLD_FAILS="1"))
    assert r.returncode == 1 and "could not turn on" in r.stdout, r.stdout
    assert not (tmp_path / ".config" / "autostart" / "awake-on.desktop").exists()


STANDIN_SCREENSAVER = r"""
import sys, time
from gi.repository import Gio, GLib
time.sleep(float(sys.argv[1]))   # the desktop's screen-saver service starts late
node = Gio.DBusNodeInfo.new_for_xml(
    "<node><interface name='org.freedesktop.ScreenSaver'><method name='Inhibit'>"
    "<arg type='s' direction='in'/><arg type='s' direction='in'/><arg type='u' direction='out'/>"
    "</method></interface></node>")
def bus(conn, name):
    conn.register_object('/org/freedesktop/ScreenSaver', node.interfaces[0],
                         lambda c, s, p, i, m, a, inv: inv.return_value(GLib.Variant('(u)', (7,))), None, None)
Gio.bus_own_name(Gio.BusType.SESSION, 'org.freedesktop.ScreenSaver', 0, bus, None, None)
GLib.MainLoop().run()
"""
HELPER_DRIVER = r"""
import json, os, subprocess, sys, time
helper, standin, d, delay, drop = sys.argv[1:]
P = lambda n: os.path.join(d, n)
s = subprocess.Popen([sys.executable, standin, delay])
env = dict(os.environ, DBUS_SYSTEM_BUS_ADDRESS='unix:path=' + P('no-system-bus'))   # never the real logind
t0 = time.monotonic()
h = subprocess.Popen([sys.executable, '-I', helper, 'hold', 'display', P('pid'), P('until'), '0', P('err'),
                      P('held'), '10'], env=env)
open(P('pid'), 'w').write(str(h.pid))   # as 'awake _resume' does before it becomes the helper
if drop:
    time.sleep(float(drop)); os.remove(P('pid'))   # 'awake off' while it waits
while time.monotonic() - t0 < 15 and h.poll() is None and not os.path.exists(P('held')):
    time.sleep(0.05)
out = {'after': round(time.monotonic() - t0, 1), 'held': open(P('held')).read() if os.path.exists(P('held')) else None}
time.sleep(0.3)
out.update(running=h.poll() is None, pid=open(P('pid')).read() if os.path.exists(P('pid')) else None, mine=str(h.pid))
h.terminate(); h.wait(5)
out['pid_after_stop'] = os.path.exists(P('pid'))
s.terminate(); s.wait(5)
print(json.dumps(out))
"""


def system_python_with_gi():
    py = "/usr/bin/python3"
    ok = os.path.exists(py) and shutil.which("dbus-run-session") and \
        subprocess.run([py, "-c", "import gi"], capture_output=True).returncode == 0
    return py if ok else None


@linux_only
@pytest.mark.skipif(not system_python_with_gi(), reason="needs /usr/bin/python3 with PyGObject and dbus-run-session")
@pytest.mark.parametrize("drop", ["", "0.5"])
def test_linux_helper_waits_for_the_desktop_at_login(tmp_path, drop):
    # The real helper, on a private D-Bus session where the screen-saver service appears after 1.5s.
    import json
    text = LINUX.read_text()
    start = text.index("cat <<'PY'\n") + len("cat <<'PY'\n")
    (tmp_path / "helper.py").write_text(text[start:text.index("\nPY\n", start) + 1])
    (tmp_path / "standin.py").write_text(STANDIN_SCREENSAVER)
    (tmp_path / "driver.py").write_text(HELPER_DRIVER)
    r = subprocess.run(["dbus-run-session", "--", system_python_with_gi(), str(tmp_path / "driver.py"),
                        str(tmp_path / "helper.py"), str(tmp_path / "standin.py"), str(tmp_path), "1.5", drop],
                       capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    if not drop:   # it waited, went on soon after the service came, and holds the screen
        assert out["held"] == "screen:freedesktop" and 1.4 <= out["after"] <= 3.5, out
        assert out["running"] and out["pid"] == out["mine"] and not out["pid_after_stop"], out
    else:          # 'awake off' took its pid file meanwhile: it gives up and writes nothing back
        assert out["held"] is None and not out["running"] and out["pid"] is None, out


# ---- macOS ----
@mac_only
@pytest.mark.parametrize("path", ["awake", "install.sh"])
def test_mac_syntax(path, tmp_path):
    assert run(["zsh", "-n", REPO / path], tmp_path).returncode == 0


@mac_only
def test_mac_version_and_help(tmp_path):
    assert run([MAC, "--version"], tmp_path).stdout.strip() == f"awake {script_version(MAC)}"
    r = run([MAC, "help"], tmp_path)
    assert r.returncode == 0 and "awake jiggle" in r.stdout


@mac_only
def test_mac_rejects_bad_times(tmp_path):
    r = run([MAC, "2x"], tmp_path)
    assert r.returncode == 1 and "unknown command or time" in r.stdout
    r = run([MAC, "until", "5"], tmp_path)
    assert r.returncode == 1 and "bad time" in r.stdout
    assert not (tmp_path / ".awake" / "pid").exists()


@mac_only
def test_mac_clamshell_only_reads(tmp_path):
    """awake clamshell prints the state and never runs sudo or changes power settings."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    calls = tmp_path / "calls.log"
    (fake / "sudo").write_text(f'#!/bin/sh\necho "sudo $*" >> "{calls}"\nexit 1\n')
    (fake / "pmset").write_text(f'#!/bin/sh\necho "pmset $*" >> "{calls}"\nexec /usr/bin/pmset "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    r = run([MAC, "clamshell"], tmp_path, env={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "closing the lid sleeps the Mac:" in r.stdout
    assert "sleep disabled (pmset):" in r.stdout
    logged = calls.read_text().splitlines() if calls.exists() else []
    assert not [c for c in logged if c.startswith("sudo")]
    assert all(c.split()[1] == "-g" for c in logged if c.startswith("pmset"))


@mac_only
def test_mac_clamshell_does_not_claim_virtual_display_counts(tmp_path):
    """With lid-sleep reported, the hint must not promise a virtual display fixes it."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "ioreg").write_text(
        '#!/bin/sh\necho \'"AppleClamshellState" = No\'\necho \'"AppleClamshellCausesSleep" = Yes\'\n'
        'echo \'"SleepDisabled" = No\'\n')
    (fake / "ioreg").chmod(0o755)
    r = run([MAC, "clamshell"], tmp_path, env={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Closing the lid will put this Mac to sleep" in r.stdout
    assert "may count as a monitor" not in r.stdout
    assert "not known to count" in r.stdout
    assert "sudo pmset -a disablesleep 1" in r.stdout


@mac_only
def test_mac_all_off_leaves_display_alone(tmp_path):
    """Plain `awake all off` never touches the virtual display."""
    env, calls = fake_vdisplay(tmp_path, 0)
    r = run([MAC, "all", "off"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "everything is off" in r.stdout and "virtual display" not in r.stdout
    assert not calls.exists() or "vdisplay stop" not in calls.read_text()


@mac_only
@pytest.mark.parametrize("args", [["all", "off", "--display"], ["all", "--display", "off"],
                                  ["all", "--display", "stop"]])
def test_mac_all_off_display_flag_removes_display(tmp_path, args):
    """`--display` (in any position) also stops the virtual display."""
    env, calls = fake_vdisplay(tmp_path, 0)
    r = run([MAC] + args, tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "including the virtual display" in r.stdout
    assert "vdisplay stop" in calls.read_text()


@mac_only
def test_mac_all_off_display_flag_without_vdisplay(tmp_path):
    """`--display` with the add-on not installed says so and still turns the rest off."""
    if Path("/opt/homebrew/bin/vdisplay").exists():
        pytest.skip("vdisplay is really installed on this Mac")
    r = run([MAC, "all", "off", "--display"], tmp_path, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "display add-on is not installed" in r.stdout and "everything is off" in r.stdout


@mac_only
def test_mac_all_bad_time_usage_mentions_display(tmp_path):
    r = run([MAC, "all", "bogus", "--display"], tmp_path)
    assert r.returncode == 1 and "[--display]" in r.stdout


@mac_only
def test_mac_all_off_reports_failure(tmp_path):
    """If a part can't be turned off, `awake all off` says so and exits 1, not 'everything is off'."""
    la = tmp_path / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    (la / "com.jrmma412.awake.agent.plist").write_text("<plist/>")
    la.chmod(0o500)   # rm of the plist now fails
    try:
        r = run([MAC, "all", "off"], tmp_path)
    finally:
        la.chmod(0o700)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "not everything could be turned off" in r.stdout
    assert "everything is off" not in r.stdout


@mac_only
def test_mac_all_off_ok_exits_zero(tmp_path):
    r = run([MAC, "all", "off"], tmp_path)
    assert r.returncode == 0 and "awake all: everything is off" in r.stdout


@mac_only
def test_mac_until_time_stops_at_a_flag(tmp_path):
    """`until 5pm --display` must not read '--display' as part of the time."""
    env, _ = fake_vdisplay(tmp_path, 0)
    r = run([MAC, "display", "status", "until", "5pm", "--display"], tmp_path, env=env)
    assert "bad time" not in r.stdout and "awake: until" in r.stdout, r.stdout + r.stderr
    r = run([MAC, "display", "status", "until", "5", "pm"], tmp_path, env=env)   # "5 pm" still joins
    assert "bad time" not in r.stdout and "awake: until" in r.stdout, r.stdout + r.stderr


@mac_only
def test_mac_on_reports_failed_start(tmp_path):
    """If caffeinate dies at once, `awake on` must not say ON; it restores the setting and exits 1."""
    env, log = fake_system(tmp_path, "exit 1")
    r = run([MAC, "on"], tmp_path, env=env)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "could not start caffeinate" in r.stdout and "awake: ON" not in r.stdout
    writes = [l for l in log.read_text().splitlines() if " write " in l]
    assert writes[0].endswith("-int 0") and writes[-1].endswith("-int 1200"), writes
    assert not (tmp_path / ".awake" / "pid").exists()


@mac_only
def test_mac_display_off_reports_failure(tmp_path):
    """`display off` / `all off --display` say so, and exit 1, if the display is still running."""
    env, calls = fake_vdisplay(tmp_path, 0, stop_works=False)
    r = run([MAC, "display", "off"], tmp_path, env=env)
    assert r.returncode == 1 and "could not fully remove" in r.stdout and "display OFF" not in r.stdout
    r = run([MAC, "all", "off", "--display"], tmp_path, env=env)
    assert r.returncode == 1 and "not everything could be turned off" in r.stdout
    assert "including the virtual display" not in r.stdout


@mac_only
def test_mac_jiggle_off_busy_exits_1(tmp_path):
    """`awake jiggle off` must not report success when another awake command holds the lock."""
    (tmp_path / ".awake" / "lock").mkdir(parents=True)
    r = run([MAC, "jiggle", "off"], tmp_path)
    assert r.returncode == 1 and "busy" in r.stdout


@mac_only
def test_mac_restore_skips_when_newer_on_is_running(tmp_path):
    """A late `_restore` from an old timer must not undo a newer `awake on`'s saved setting."""
    env, log = fake_system(tmp_path)
    cc = shutil.which("cc")
    if not cc:
        pytest.skip("needs a C compiler to make a process named caffeinate")
    src = tmp_path / "c.c"
    src.write_text("#include <unistd.h>\nint main(void){sleep(30);return 0;}\n")
    exe = tmp_path / "fakebin" / "caffeinate"
    subprocess.run([cc, str(src), "-o", str(exe)], check=True)   # a real process whose name is caffeinate
    proc = subprocess.Popen([str(exe)])
    time.sleep(0.3)
    try:
        d = tmp_path / ".awake"
        d.mkdir(parents=True)
        (d / "pid").write_text(str(proc.pid))
        (d / "idleTime").write_text("1200")
        r = run([MAC, "_restore"], tmp_path, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        assert not log.exists() or " write " not in log.read_text()
        assert (d / "idleTime").exists()   # still waiting for the newer run's own `awake off`
    finally:
        proc.kill()


@mac_only
def test_mac_clamshell_battery_note(tmp_path):
    """On battery, a 'won't sleep' reading is flagged as only a prediction."""
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "ioreg").write_text('#!/bin/sh\necho \'"AppleClamshellState" = No\'\necho \'"AppleClamshellCausesSleep" = No\'\n')
    (fake / "pmset").write_text("#!/bin/sh\n[ \"$1\" = -g ] && [ \"$2\" = batt ] && echo \"Now drawing from 'Battery Power'\"\nexit 0\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    r = run([MAC, "clamshell"], tmp_path, env={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert "only macOS's prediction" in r.stdout


@mac_only
def test_mac_clamshell_bad_argument(tmp_path):
    r = run([MAC, "clamshell", "on"], tmp_path)
    assert r.returncode == 1 and "usage: awake clamshell" in r.stdout


LID_FILE = "[Login]\nHandleLidSwitchExternalPower=lock\nHandleLidSwitchDocked=ignore\n"


def fake_logind(tmp_path, lid=True, closed=False, ac=True, docked=False, bat="suspend", ext="", dock="ignore",
                logind=True, lock=None):
    """A stand-in busctl (logind + UPower answers) and a sudo that only logs, both first on PATH.
    lock: (what, who, why, uid, pid) of one more inhibitor lock. logind=False: logind doesn't answer."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    b = lambda v: "true" if v else "false"
    locks = '["sleep","UPower","x","delay",0,1]'
    if lock:
        what, who, why, uid, pid = lock
        locks += f',["{what}","{who}","{why}","block",{uid},{pid}]'
    say = (lambda line: line) if logind else (lambda line: "exit 1")
    q = '"'   # built outside the f-string below: Python < 3.12 allows no backslash inside {...}
    s_bat, s_ext, s_dock = (say(f"echo 's {q}{v}{q}'") for v in (bat, ext, dock))
    (fake / "busctl").write_text(f"""#!/bin/sh
case "$*" in
  *ListInhibitors*) echo '{{"type":"a(ssssuu)","data":[[{locks}]]}}';;
  *LidIsPresent) echo "b {b(lid)}";;
  *LidClosed) {say(f'echo "b {b(closed)}"')};;
  *OnExternalPower) {say(f'echo "b {b(ac)}"')};;
  *" Docked") {say(f'echo "b {b(docked)}"')};;
  *HandleLidSwitch) {s_bat};;
  *HandleLidSwitchExternalPower) {s_ext};;
  *HandleLidSwitchDocked) {s_dock};;
  *) exit 1;;
esac
""")
    (fake / "sudo").write_text(f'#!/bin/sh\necho "sudo $*" >> "{calls}"\nexit 1\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    return {"PATH": f"{fake}:{os.environ['PATH']}"}, calls


def printed_commands(out):
    """The indented command lines awake prints for you to run."""
    return [ln.strip() for ln in out.splitlines() if re.match(r"  (sudo|printf) ", ln)]


@linux_only
def test_linux_clamshell_no_lid(tmp_path):
    env, calls = fake_logind(tmp_path, lid=False)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "lid:" in r.stdout and "doesn't report a lid" in r.stdout and "sudo" not in r.stdout
    assert not calls.exists()


@linux_only
def test_linux_clamshell_prints_working_commands_and_never_runs_sudo(tmp_path):
    env, calls = fake_logind(tmp_path)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "closing the lid right now:" in r.stdout and "suspend (plugged in)" in r.stdout
    assert "Closing the lid while plugged in does: suspend." in r.stdout
    cmds = printed_commands(r.stdout)
    assert cmds[-2] == "sudo systemctl reload systemd-logind"
    # Pasted as one block, every printed line must be valid shell (no stray notes on a command line) ...
    assert subprocess.run(["bash", "-n"], input="\n".join(cmds), text=True).returncode == 0
    # ... and the printf must write exactly the drop-in we mean.
    printf = next(c for c in cmds if c.startswith("printf "))
    assert printf.endswith("| sudo tee " + str(tmp_path / "awake-lid.conf"))
    out = subprocess.run(["bash", "-c", printf.split(" | ")[0]], capture_output=True, text=True).stdout
    assert out == LID_FILE
    assert not calls.exists()   # printed for you to run, never run
    assert not (tmp_path / "awake-lid.conf").exists()


@linux_only
@pytest.mark.parametrize("bat,ext,expect", [("suspend", "lock", "won't suspend this PC while it's plugged in"),
                                            ("ignore", "", "plugged in or on battery")])
def test_linux_clamshell_lid_already_kept_running(tmp_path, bat, ext, expect):
    env, _ = fake_logind(tmp_path, bat=bat, ext=ext)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert expect in r.stdout and "To undo" not in r.stdout and "sudo" not in r.stdout
    (tmp_path / "awake-lid.conf").write_text(LID_FILE)   # awake's own setting: offer the undo
    out = run([LINUX, "clamshell"], tmp_path, env=env).stdout
    assert printed_commands(out) == ["sudo rm " + str(tmp_path / "awake-lid.conf") + " && sudo systemctl reload systemd-logind"]


@linux_only
def test_linux_clamshell_file_not_in_effect(tmp_path):
    env, _ = fake_logind(tmp_path)   # logind still says suspend
    (tmp_path / "awake-lid.conf").write_text(LID_FILE)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert "exists but isn't in effect" in r.stdout and "sudo tee" not in r.stdout
    assert "sudo systemctl reload systemd-logind" in printed_commands(r.stdout)


@linux_only
def test_linux_clamshell_on_battery_lid_closed(tmp_path):
    env, _ = fake_logind(tmp_path, ac=False, closed=True)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert re.search(r"power:\s+battery\n", r.stdout) and re.search(r"lid:\s+closed\n", r.stdout)
    assert re.search(r"right now:\s+suspend \(on battery\)", r.stdout)


@linux_only
def test_linux_clamshell_docked(tmp_path):
    env, _ = fake_logind(tmp_path, ac=False, docked=True)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert "ignore (2+ displays or docked)" in r.stdout
    env, _ = fake_logind(tmp_path, ext="lock", dock="suspend")
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert "with 2+ displays or docked does: suspend" in r.stdout and "while plugged in does" not in r.stdout


@linux_only
def test_linux_clamshell_logind_silent(tmp_path):
    env, _ = fake_logind(tmp_path, logind=False)
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert r.returncode == 0 and "Couldn't read the lid settings" in r.stdout and "sudo" not in r.stdout


@linux_only
def test_linux_clamshell_gnome_took_the_lid(tmp_path):
    """GNOME's lock says your user name as "who": awake names the program from its process instead."""
    gsd = tmp_path / "gsd-power"
    gsd.symlink_to(shutil.which("sleep"))
    proc = subprocess.Popen([str(gsd), "30"])
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
        env, _ = fake_logind(tmp_path, lock=("handle-lid-switch", user,
                                             "External monitor attached or configuration changed recently",
                                             os.getuid(), proc.pid))
        r = run([LINUX, "clamshell"], tmp_path, env=env)
    finally:
        proc.kill()
        proc.wait()
    assert "lid handled by:" in r.stdout and "gsd-power (External monitor attached" in r.stdout
    assert "gsd-power is handling the lid" in r.stdout and f"{user} is handling" not in r.stdout
    assert "sudo tee" not in r.stdout


@linux_only
def test_linux_clamshell_kde_took_the_lid(tmp_path):
    """A real program name in "who" is kept as is (/proc/PID/comm would cut it to 15 characters)."""
    proc = subprocess.Popen([shutil.which("sleep"), "30"])
    try:
        env, _ = fake_logind(tmp_path, lock=("handle-power-key:handle-lid-switch", "org_kde_powerdevil",
                                             "KDE handles power events", os.getuid(), proc.pid))
        r = run([LINUX, "clamshell"], tmp_path, env=env)
    finally:
        proc.kill()
        proc.wait()
    assert "org_kde_powerdevil is handling the lid" in r.stdout and "sudo tee" not in r.stdout


@linux_only
def test_linux_clamshell_counts_another_users_lid_lock(tmp_path):
    # logind obeys a lock from a process outside any login session (e.g. a user service), whoever owns
    # it; it only skips locks from inactive sessions. (No such process here: it counts.)
    env, _ = fake_logind(tmp_path, lock=("handle-lid-switch", "PowerDevil", "x", os.getuid() + 1, 2 ** 31 - 1))
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert "PowerDevil is handling the lid" in r.stdout and "sudo tee" not in r.stdout


@linux_only
def test_linux_clamshell_unknown_power_source(tmp_path):
    env, _ = fake_logind(tmp_path, ext="lock")
    fake = Path(env["PATH"].split(":")[0]) / "busctl"
    fake.write_text(fake.read_text().replace('*OnExternalPower) echo "b true";;', "*OnExternalPower) exit 1;;"))
    r = run([LINUX, "clamshell"], tmp_path, env=env)
    assert re.search(r"power:\s+unknown\n", r.stdout)
    assert "lock if plugged in, suspend on battery (power source unknown)" in r.stdout


@linux_only
def test_linux_clamshell_bad_argument(tmp_path):
    r = run([LINUX, "clamshell", "on"], tmp_path)
    assert r.returncode == 1 and "usage: awake clamshell" in r.stdout


@linux_only
def test_linux_status_reminds_about_the_lid_setting(tmp_path):
    env, _ = fake_logind(tmp_path, ext="lock")
    assert "clamshell:" not in run([LINUX, "status"], tmp_path, env=env).stdout
    (tmp_path / "awake-lid.conf").write_text(LID_FILE)
    r = run([LINUX, "status"], tmp_path, env=env)
    assert r.returncode == 0 and "clamshell: closing the lid won't suspend" in r.stdout
    env, _ = fake_logind(tmp_path)   # file there, but logind still suspends
    r = run([LINUX, "status"], tmp_path, env=env)
    assert r.returncode == 0 and "isn't in effect (plugged in, the lid still does: suspend)" in r.stdout


@linux_only
def test_linux_all_off_without_agent(tmp_path):
    r = run([LINUX, "all", "off"], tmp_path)
    assert r.returncode == 0
    assert "nothing to stop (it was never installed" in r.stdout
    assert r.stdout.strip().endswith("awake all: everything is off")


@linux_only
def test_linux_all_off_says_so_when_busy(tmp_path):
    (tmp_path / ".awake" / "lock").mkdir(parents=True)   # another awake command holds the lock
    r = run([LINUX, "all", "off"], tmp_path)
    assert r.returncode == 1 and "busy" in r.stdout
    assert "everything is off" not in r.stdout and "not everything could be turned off" in r.stdout


@linux_only
@pytest.mark.parametrize("args", [["jiggle", "bogus"], ["jiggle", "random", "bogus"], ["all", "random", "bogus"]])
def test_linux_bad_jiggle_arguments_print_usage(tmp_path, args):
    r = run([LINUX] + args, tmp_path)
    assert r.returncode == 1 and "usage: awake" in r.stdout and "[simple|random]" in r.stdout
    assert not (tmp_path / ".awake" / "jiggle.pid").exists()


def fake_vdisplay(tmp_path, status_rc=0, stop_works=True):
    """A stand-in vdisplay on PATH: logs its calls, and `status` answers with status_rc.
    After `stop`, status says "not running" (rc 1) when stop_works, else it keeps answering status_rc."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    calls = tmp_path / "vd-calls.log"
    stopped = tmp_path / "vd-stopped"
    (fake / "vdisplay").write_text(f"""#!/bin/sh
echo "vdisplay $*" >> "{calls}"
[ "$1" = stop ] && {"touch" if stop_works else "true"} "{stopped}"
if [ "$1" = status ]; then
  if [ -e "{stopped}" ] || [ {status_rc} -eq 1 ]; then echo "vdisplay: not running"; exit 1; fi
  echo "vdisplay: running (pid 4242)"
  echo '  display id 17, 1920x1080 @ 60Hz, name "vdisplay"'
  exit {status_rc}
fi
exit 0
""")
    (fake / "vdisplay").chmod(0o755)
    return {"PATH": f"{fake}:{os.environ['PATH']}"}, calls


def fake_system(tmp_path, caffeinate_body="exit 0"):
    """Fake defaults/killall/caffeinate on PATH so `awake on` never touches the real settings."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    log = tmp_path / "defaults.log"
    (fake / "defaults").write_text(f"""#!/bin/sh
echo "defaults $*" >> "{log}"
case "$*" in *read*) echo 1200;; esac
exit 0
""")
    (fake / "killall").write_text("#!/bin/sh\nexit 0\n")
    (fake / "caffeinate").write_text(f"#!/bin/sh\n{caffeinate_body}\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    return {"PATH": f"{fake}:{os.environ['PATH']}"}, log


@mac_only
def test_mac_display_not_installed(tmp_path):
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}   # no Homebrew, no vdisplay
    if Path("/opt/homebrew/bin/vdisplay").exists():
        pytest.skip("vdisplay is really installed on this Mac")
    r = run([MAC, "display", "status"], tmp_path, env=env)
    assert r.returncode == 0 and "display: not installed" in r.stdout
    # Not in a terminal: installs nothing. (awake finds Homebrew in /opt/homebrew even when PATH
    # lacks it, so on a Mac with Homebrew it asks to be run in Terminal; without, it says so.)
    r = run([MAC, "display"], tmp_path, env=env)
    assert r.returncode == 1
    assert "needs installing" in r.stdout or "installed with Homebrew" in r.stdout
    assert "installing vdisplay" not in r.stdout
    # awake status stays quiet about the add-on when it isn't installed.
    assert "display:" not in run([MAC, "status"], tmp_path, env=env).stdout


@mac_only
@pytest.mark.parametrize("rc,expect", [(0, "display: ON (virtual display id 17, 1920x1080 @ 60Hz"),
                                       (1, "display: OFF"),
                                       (2, "hasn't brought the virtual display online")])
def test_mac_display_status_reads_vdisplay(tmp_path, rc, expect):
    env, calls = fake_vdisplay(tmp_path, rc)
    r = run([MAC, "display", "status"], tmp_path, env=env)
    assert expect in r.stdout
    assert r.returncode == (1 if rc == 2 else 0)
    assert expect in run([MAC, "status"], tmp_path, env=env).stdout
    assert "virtual display (awake display):" in run([MAC, "clamshell"], tmp_path, env=env).stdout


@mac_only
def test_mac_display_menu_items(tmp_path):
    env, _ = fake_vdisplay(tmp_path, 0)
    out = run([MAC, "_menu"], tmp_path, env=env).stdout
    assert "Virtual display: ON" in out and "param1=display param2=off" in out
    env, _ = fake_vdisplay(tmp_path, 1)   # same fake, now reporting "not running"
    out = run([MAC, "_menu"], tmp_path, env=env).stdout
    assert "param1=display param2=on" in out


@mac_only
def test_mac_display_off_stops_vdisplay(tmp_path):
    env, calls = fake_vdisplay(tmp_path, 0)
    r = run([MAC, "display", "off"], tmp_path, env=env)
    assert r.returncode == 0 and "display OFF" in r.stdout
    assert "vdisplay stop" in calls.read_text()


@mac_only
def test_mac_display_bad_argument(tmp_path):
    r = run([MAC, "display", "bogus"], tmp_path)
    assert r.returncode == 1 and "usage: awake display" in r.stdout


@mac_only
@pytest.mark.parametrize("plist", ["sh.brew.vdisplay.plist", "homebrew.mxcl.vdisplay.plist"])
def test_mac_display_sees_login_item(tmp_path, plist):
    env, _ = fake_vdisplay(tmp_path, 0)
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / plist).write_text("<plist/>")
    assert "starts at login" in run([MAC, "display", "status"], tmp_path, env=env).stdout


# ---- Linux virtual display (awake display) ----
FAKE_RANDR = r"""#!/bin/sh
echo "cosmic-randr $* WAYLAND_DISPLAY=$WAYLAND_DISPLAY" >> "@CALLS@"
@ANSWER@
read en w h < "@STATE@"
case "$1" in
  list)
    echo 'output "DP-3" enabled=#true {'
    echo '  modes {'
    echo '    mode 2560 1440 164958 current=#true preferred=#true'
    echo '    mode 1920 1080 60000'
    echo '  }'
    echo '}'
    echo "output \"Virtual-1\" enabled=#$([ "$en" = false ] && echo false || echo true) {"
    echo '  position 2560 0'
    [ "$en" = mirror ] && echo '  mirroring "DP-3"'
    echo '  modes {'
    cur=""
    for m in "4096 2160 60000" "2560 1600 59987" "2560 1600 59972" "1920 1080 60000" "1280 720 60000" "1024 768 60004"; do
      set -- $m; extra=""
      if [ "$en" != false ] && [ "$en" != mirror ] && [ -z "$cur" ] && [ "$1" = "$w" ] && [ "$2" = "$h" ]; then extra=" current=#true"; cur=1; fi
      [ "$1" = 1024 ] && extra="$extra preferred=#true"
      echo "    mode $1 $2 $3$extra"
    done
    echo '  }'
    echo '}';;
  mode) echo "true $5 $6" > "@STATE@";;         # mode --refresh HZ NAME W H (like COSMIC, it also turns it on)
  enable) echo "true $w $h" > "@STATE@";;
  disable) echo "false $w $h" > "@STATE@";;
esac
"""


_VKMS_LOGS = []   # every fake_vkms() log, checked after each test


@pytest.fixture(autouse=True)
def _display_never_runs_sudo_or_switches_the_display(tmp_path):
    """For every display test: awake never ran sudo, and never switched the virtual display on or off
    (cosmic-randr enable/disable once froze COSMIC). It asks for tmp_path so it runs before pytest
    may delete that folder."""
    yield
    while _VKMS_LOGS:
        for ln in randr_calls(_VKMS_LOGS.pop()):
            assert not re.match(r"sudo |cosmic-randr (enable|disable)\b", ln), ln


def fake_vkms(tmp_path, loaded=True, connected=True, boot=False, enabled=True, mode=(1024, 768), answer=True,
              desktop="COSMIC", cosmic_running=True, has_driver=True, kernel_updated=False, vm_screen=False,
              sysfs_on=True):
    """A stand-in kernel (the sysfs bits awake reads), a modules-load.d folder, and a cosmic-randr
    that keeps the virtual display's state in a file. Paths match the AWAKE_* defaults in run().
    vm_screen adds a VM's own screen as Virtual-1, so vkms's is Virtual-2 (the kernel numbers
    connectors of a type across all cards). kernel_updated: this kernel's module folder is gone."""
    drm = tmp_path / "sys-class-drm"
    devices = tmp_path / "sys-devices"
    (devices / "faux" / "vkms").mkdir(parents=True)
    (devices / "pci0").mkdir()
    (devices / "pci1").mkdir()
    vk, gpu, virt = ("card1", "card2", "Virtual-2") if vm_screen else ("card0", "card1", "Virtual-1")
    cards = [(vk, devices / "faux" / "vkms"), (gpu, devices / "pci0")]
    conns = [(vk + "-" + virt, "connected" if connected else "disconnected", sysfs_on),
             (vk + "-Writeback-1", "unknown", False), (gpu + "-DP-3", "connected", True)]
    if vm_screen:   # listed first, so awake has to check which driver each screen belongs to
        cards.append(("card0", devices / "pci1"))
        conns.append(("card0-Virtual-1", "connected", True))
    for card, dev in cards:
        (drm / card).mkdir(parents=True)
        (drm / card / "device").symlink_to(dev)
    for conn, status, on in conns:
        (drm / conn).mkdir()
        (drm / conn / "status").write_text(status + "\n")
        (drm / conn / "enabled").write_text("enabled\n" if on else "disabled\n")
    if loaded:
        (tmp_path / "sys-module-vkms").mkdir()
    if not kernel_updated:
        (tmp_path / "lib-modules" / os.uname().release).mkdir(parents=True)
    boot_file = tmp_path / "modules-load.d" / "awake-vdisplay.conf"
    boot_file.parent.mkdir()
    if boot:
        boot_file.write_text("vkms\n")
    state = tmp_path / "randr.state"
    state.write_text("%s %d %d\n" % ("true" if enabled else "false", mode[0], mode[1]))
    calls = tmp_path / "calls.log"
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    randr = FAKE_RANDR.replace("@CALLS@", str(calls)).replace("@STATE@", str(state))
    (fake / "cosmic-randr").write_text(randr.replace("@ANSWER@", "" if answer else "exec sleep 30"))
    (fake / "sudo").write_text('#!/bin/sh\necho "sudo $*" >> "%s"\nexit 1\n' % calls)
    (fake / "pgrep").write_text('#!/bin/sh\ncase "$*" in *cosmic-comp*) exit %d;; esac\nexit 1\n'
                                % (0 if cosmic_running else 1))
    (fake / "modinfo").write_text('#!/bin/sh\n[ "$*" = "-n vkms" ] && [ %s = yes ] && echo /lib/modules/test/vkms.ko\n'
                                  % ("yes" if has_driver else "no"))
    for f in fake.iterdir():
        f.chmod(0o755)
    env = {"PATH": "%s:%s" % (fake, os.environ["PATH"]), "WAYLAND_DISPLAY": "wayland-test",
           "XDG_CURRENT_DESKTOP": desktop}
    _VKMS_LOGS.append(calls)
    return env, calls, state, boot_file


def randr_calls(calls):
    return [ln for ln in calls.read_text().splitlines()] if calls.exists() else []


@linux_only
def test_linux_display_not_set_up_prints_the_boot_command(tmp_path):
    env, calls, _, boot_file = fake_vkms(tmp_path, loaded=False)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1, r.stdout + r.stderr
    cmds = [ln.strip() for ln in r.stdout.splitlines() if ln.startswith("  ")]
    assert cmds == ["echo vkms | sudo tee %s" % boot_file]
    assert subprocess.run(["bash", "-n"], input="\n".join(cmds), text=True).returncode == 0
    assert not calls.exists()   # neither sudo nor cosmic-randr ran
    assert run([LINUX, "display", "status"], tmp_path, env=env).stdout == "display: not set up (add it with 'awake display')\n"
    assert "display:" not in run([LINUX, "status"], tmp_path, env=env).stdout   # status stays quiet until it's set up


@linux_only
def test_linux_display_set_up_waits_for_the_restart(tmp_path):
    env, calls, _, _ = fake_vkms(tmp_path, loaded=False, boot=True)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 0 and "starts at the next restart" in r.stdout, r.stdout
    assert "display: set up; it starts at the next restart" in run([LINUX, "status"], tmp_path, env=env).stdout
    r = run([LINUX, "display", "2560x1600"], tmp_path, env=env)   # a size can't be set until then: say so
    assert r.returncode == 0 and "Run 'awake display 2560x1600' again after the restart" in r.stdout, r.stdout
    assert not calls.exists()


@linux_only
def test_linux_display_kernel_without_vkms(tmp_path):
    env, calls, _, boot_file = fake_vkms(tmp_path, loaded=False, has_driver=False)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1 and "no vkms driver" in r.stdout and "sudo" not in r.stdout, r.stdout


@linux_only
def test_linux_display_kernel_updated_without_a_restart(tmp_path):
    # modinfo can't find vkms because this kernel's module folder is gone (a kernel update not yet
    # booted): that's no reason to hold back the setup command, which works after the restart.
    env, calls, _, boot_file = fake_vkms(tmp_path, loaded=False, has_driver=False, kernel_updated=True)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1 and "  echo vkms | sudo tee %s" % boot_file in r.stdout.splitlines(), r.stdout


@linux_only
def test_linux_display_sets_1080p_and_never_switches_it(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, boot=True)   # COSMIC put it at the driver's default 1024x768
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout == "display: ON (virtual display Virtual-1, 1920x1080 @ 60 Hz, also after restarts)\n"
    assert state.read_text().split() == ["true", "1920", "1080"]
    log = randr_calls(calls)
    assert "cosmic-randr mode --refresh 60.000 Virtual-1 1920 1080 WAYLAND_DISPLAY=wayland-test" in log
    assert not any(" enable " in ln or " disable " in ln or ln.startswith("sudo") for ln in log)
    assert "display: ON (virtual display Virtual-1, 1920x1080 @ 60 Hz" in run([LINUX, "status"], tmp_path, env=env).stdout


@linux_only
def test_linux_display_keeps_a_size_you_chose(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, mode=(2560, 1600))
    env["LC_ALL"] = "de_DE.UTF-8"   # a decimal-comma locale (where installed) still prints 59.99
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "2560x1600 @ 59.99 Hz, until the next restart" in r.stdout
    assert r.stdout.splitlines()[-1] == "  echo vkms | sudo tee %s" % (tmp_path / "modules-load.d" / "awake-vdisplay.conf")
    assert not any(" mode " in ln for ln in randr_calls(calls))


@linux_only
@pytest.mark.parametrize("args", [["display", "2560x1600"], ["display", "on", "2560x1600"]])
def test_linux_display_sets_the_size_you_ask_for(tmp_path, args):
    env, calls, state, _ = fake_vkms(tmp_path, mode=(1920, 1080))
    r = run([LINUX] + args, tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cosmic-randr mode --refresh 59.987 Virtual-1 2560 1600 WAYLAND_DISPLAY=wayland-test" in randr_calls(calls)
    assert "2560x1600 @ 59.99 Hz" in r.stdout


@linux_only
def test_linux_display_rejects_a_size_it_does_not_offer(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, mode=(1920, 1080))
    r = run([LINUX, "display", "1234x567"], tmp_path, env=env)
    assert r.returncode == 1
    assert "can't be 1234x567. Sizes it offers: 4096x2160 2560x1600 1920x1080 1280x720 1024x768" in r.stdout
    assert state.read_text().split() == ["true", "1920", "1080"]


@linux_only
def test_linux_display_turned_off_in_cosmic_is_left_to_you(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, enabled=False, mode=(1920, 1080))
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1 and "turned off in COSMIC's display settings" in r.stdout, r.stdout
    assert state.read_text().split()[0] == "false"
    assert not any(" enable " in ln for ln in randr_calls(calls))
    assert "display: OFF (virtual display Virtual-1 is turned off" in run([LINUX, "display", "status"], tmp_path, env=env).stdout


@linux_only
def test_linux_display_size_for_a_display_turned_off_is_left_to_you(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, enabled=False, mode=(1920, 1080))
    r = run([LINUX, "display", "2560x1600"], tmp_path, env=env)   # setting a mode would also turn it on
    assert r.returncode == 1 and "turned off in COSMIC's display settings" in r.stdout, r.stdout
    assert state.read_text().split() == ["false", "1920", "1080"]
    assert not any(" mode " in ln for ln in randr_calls(calls))


@linux_only
def test_linux_display_mirroring_says_so_and_sets_no_size(tmp_path):
    env, calls, state, _ = fake_vkms(tmp_path, boot=True, mode=(1024, 768))
    state.write_text("mirror 1024 768\n")   # COSMIC lists no current mode for a mirror
    for args in (["display"], ["display", "2560x1600"], ["display", "status"], ["status"]):
        r = run([LINUX] + args, tmp_path, env=env)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "display: ON (virtual display Virtual-1, mirroring DP-3, also after restarts)" in r.stdout, r.stdout
        assert "0x0" not in r.stdout
    assert not any(" mode " in ln for ln in randr_calls(calls))


@linux_only
def test_linux_display_off_prints_the_removal_and_changes_nothing(tmp_path):
    env, calls, state, boot_file = fake_vkms(tmp_path, boot=True, mode=(1920, 1080))
    r = run([LINUX, "display", "off"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "  sudo rm %s" % boot_file in r.stdout.splitlines()
    assert boot_file.exists() and state.read_text().split() == ["true", "1920", "1080"]
    assert not calls.exists()


@linux_only
def test_linux_display_off_names_other_files_that_load_vkms(tmp_path):
    env, calls, _, boot_file = fake_vkms(tmp_path)
    other = boot_file.parent / "my modules.conf"   # a space in the name: still one file
    other.write_text("lp\nvkms\n")
    r = run([LINUX, "display", "off"], tmp_path, env=env)
    out = r.stdout.splitlines()
    assert "vkms is loaded at boot by %s: remove its 'vkms' line (as root), then restart." % other in out, r.stdout
    assert "sudo rm" not in r.stdout and "Run this yourself" not in r.stdout, r.stdout
    boot_file.write_text("vkms\n")   # awake's own file too: its sudo rm, and the other one "also" loads it
    out = run([LINUX, "display", "off"], tmp_path, env=env).stdout.splitlines()
    assert out[1:3] == ["Run this yourself, then restart the PC:", "  sudo rm %s" % boot_file], out
    assert "vkms is also loaded at boot by %s: remove its 'vkms' line (as root), then restart." % other in out, out


@linux_only
def test_linux_display_off_before_the_restart(tmp_path):
    env, calls, _, boot_file = fake_vkms(tmp_path, loaded=False, boot=True)
    r = run([LINUX, "display", "off"], tmp_path, env=env)
    assert r.returncode == 0 and r.stdout.splitlines() == [
        "awake: the virtual display isn't there yet: it starts at the next restart, when the vkms driver loads.",
        "To cancel it, run this yourself:", "  sudo rm %s" % boot_file], r.stdout


@linux_only
def test_linux_display_off_when_not_set_up(tmp_path):
    env, calls, _, _ = fake_vkms(tmp_path, loaded=False)
    r = run([LINUX, "display", "off"], tmp_path, env=env)
    assert r.returncode == 0 and "nothing to turn off" in r.stdout


@linux_only
@pytest.mark.parametrize("how", ["no desktop", "GNOME", "SSH, COSMIC not running"])
def test_linux_display_on_another_desktop(tmp_path, how):
    kw = {"GNOME": dict(desktop="ubuntu:GNOME", cosmic_running=False),
          "SSH, COSMIC not running": dict(desktop="", cosmic_running=False)}
    env, calls, _, _ = fake_vkms(tmp_path, **kw.get(how, {}))
    if how == "no desktop":
        runtime = tmp_path / "runtime"   # no Wayland socket to talk to
        runtime.mkdir()
        env.update(WAYLAND_DISPLAY="", XDG_RUNTIME_DIR=str(runtime))
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 0 and "isn't COSMIC" in r.stdout, r.stdout
    assert "display: ON (virtual display Virtual-1, until the next restart)" in r.stdout   # from sysfs
    assert not calls.exists()


@linux_only
def test_linux_display_cosmic_not_answering(tmp_path):
    env, calls, _, _ = fake_vkms(tmp_path, answer=False)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1 and "COSMIC didn't answer" in r.stdout, r.stdout


@linux_only
def test_linux_display_finds_the_desktop_from_ssh(tmp_path):
    import socket
    env, calls, _, _ = fake_vkms(tmp_path, mode=(1920, 1080))
    runtime = tmp_path / "rt"
    runtime.mkdir()
    (runtime / "wayland-0.lock").write_text("")
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(runtime / "wayland-1"))
    try:
        env.update(WAYLAND_DISPLAY="", XDG_RUNTIME_DIR=str(runtime), XDG_CURRENT_DESKTOP="")   # COSMIC found by its process
        r = run([LINUX, "display", "status"], tmp_path, env=env)
    finally:
        sock.close()
    assert "display: ON (virtual display Virtual-1, 1920x1080 @ 60 Hz" in r.stdout, r.stdout
    assert randr_calls(calls)[0].endswith("WAYLAND_DISPLAY=wayland-1")


@linux_only
@pytest.mark.parametrize("desktop, running", [("GNOME", True), ("COSMIC", False)])
def test_linux_display_either_sign_of_cosmic_counts(tmp_path, desktop, running):
    # XDG_CURRENT_DESKTOP set to something else on COSMIC (for app theming): its compositor still counts.
    # And XDG_CURRENT_DESKTOP=COSMIC is enough when its compositor isn't found (no pgrep, another name).
    env, calls, state, _ = fake_vkms(tmp_path, desktop=desktop, cosmic_running=running)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 0 and state.read_text().split() == ["true", "1920", "1080"], r.stdout


@linux_only
@pytest.mark.parametrize("on", [True, False])
def test_linux_display_picks_vkms_next_to_a_vm_screen(tmp_path, on):
    # In a VM, the VM's own screen is Virtual-1 and vkms's is Virtual-2: awake reports the vkms one.
    env, calls, _, _ = fake_vkms(tmp_path, vm_screen=True, sysfs_on=on, desktop="GNOME", cosmic_running=False)
    out = run([LINUX, "display", "status"], tmp_path, env=env).stdout
    assert out == ("display: ON (virtual display Virtual-2, until the next restart)\n" if on else
                   "display: OFF (virtual display Virtual-2 is connected but not in use; "
                   "turn it on in your display settings)\n"), out


@linux_only
def test_linux_display_driver_without_a_display(tmp_path):
    env, calls, _, _ = fake_vkms(tmp_path, connected=False)
    r = run([LINUX, "display"], tmp_path, env=env)
    assert r.returncode == 1 and "shows no virtual display" in r.stdout


@linux_only
@pytest.mark.parametrize("args", [["display", "bogus"], ["display", "on", "bogus"], ["display", "off", "now"],
                                  ["display", "99x1"], ["display", "on", "1920x1080", "x"]])
def test_linux_display_bad_arguments(tmp_path, args):
    env, calls, _, _ = fake_vkms(tmp_path)
    r = run([LINUX] + args, tmp_path, env=env)
    assert r.returncode == 1 and "usage: awake display" in r.stdout
    assert not calls.exists()


# ---- release automation (scripts/pin-formula.sh, used by .github/workflows/release.yml) ----
PIN = REPO / "scripts" / "pin-formula.sh"
needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="bash script")


@needs_bash
def test_pin_formula_changes_only_tag_and_revision(tmp_path):
    before = (REPO / "Formula" / "awake.rb").read_text()
    f = tmp_path / "awake.rb"
    f.write_text(before)
    rev = "0123456789abcdef0123456789abcdef01234567"
    r = subprocess.run(["bash", str(PIN), "v9.8.7", rev, str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    after = f.read_text()
    assert 'tag:      "v9.8.7",' in after and 'revision: "' + rev + '"' in after
    changed = [(a, b) for a, b in zip(before.splitlines(), after.splitlines()) if a != b]
    assert len(changed) == 2 and len(before.splitlines()) == len(after.splitlines())
    assert not (tmp_path / "awake.rb.bak").exists()
    # pinning again to the same release changes nothing
    subprocess.run(["bash", str(PIN), "v9.8.7", rev, str(f)], check=True)
    assert f.read_text() == after


@needs_bash
@pytest.mark.parametrize("tag,rev", [
    ("1.2.3", "0123456789abcdef0123456789abcdef01234567"),
    ("v1.2", "0123456789abcdef0123456789abcdef01234567"),
    ("v1.2.3", "0123456"),
    ("v1.2.3; rm -rf x", "0123456789abcdef0123456789abcdef01234567"),
])
def test_pin_formula_rejects_bad_input(tag, rev, tmp_path):
    f = tmp_path / "awake.rb"
    before = (REPO / "Formula" / "awake.rb").read_text()
    f.write_text(before)
    r = subprocess.run(["bash", str(PIN), tag, rev, str(f)], capture_output=True, text=True)
    assert r.returncode != 0 and f.read_text() == before


def test_release_workflow_is_valid_and_guarded():
    text = (REPO / ".github" / "workflows" / "release.yml").read_text()
    assert "needs: [check, tests]" in text          # nothing is published before the tests pass
    assert text.count("contents: write") == 1       # only the publish job can write
    assert "scripts/pin-formula.sh" in text


def fake_auto(tmp_path, has_auto=True, starts=True, rc=3, state="off: a physical monitor is connected"):
    """Fake vdisplay, launchctl and brew that log their calls; nothing real is touched."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    up = tmp_path / "auto-up"
    helptext = "vdisplay auto [options]" if has_auto else "vdisplay run [options]"
    (fake / "vdisplay").write_text(f"""#!/bin/sh
echo "vdisplay $*" >> "{calls}"
case "$1" in
  --help) echo "{helptext}";;
  stop) rm -f "{up}";;
  status) if [ -f "{up}" ]; then echo "vdisplay: running (pid 1), auto mode"; echo "  virtual display {state}"; exit {rc}; fi
          echo "vdisplay: not running"; exit 1;;
esac
""")
    start = f'[ "$1" = bootstrap ] && touch "{up}"' if starts else ":"
    (fake / "launchctl").write_text(f'#!/bin/sh\necho "launchctl $*" >> "{calls}"\n{start}\nexit 0\n')
    (fake / "brew").write_text(f'#!/bin/sh\necho "brew $*" >> "{calls}"\nexit 0\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    plist = tmp_path / "Library" / "LaunchAgents" / "com.jrmma412.vdisplay.auto.plist"
    return {"PATH": f"{fake}:{os.environ['PATH']}"}, calls, plist, up


@mac_only
def test_mac_display_auto_installs_login_item(tmp_path):
    env, calls, plist, _ = fake_auto(tmp_path)
    r = run([MAC, "display", "auto"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "display: auto mode, virtual display off: a physical monitor is connected (starts at login)" in r.stdout
    text = plist.read_text()
    assert "<string>auto</string>" in text and "SuccessfulExit" in text
    assert subprocess.run(["plutil", "-lint", str(plist)], capture_output=True).returncode == 0
    log = calls.read_text()
    assert log.index("vdisplay stop") < log.index("launchctl bootstrap")
    assert "brew upgrade" not in log
    assert run([MAC, "display", "status"], tmp_path, env=env).returncode == 0


@mac_only
def test_mac_display_auto_will_not_upgrade_unasked(tmp_path):
    env, calls, plist, _ = fake_auto(tmp_path, has_auto=False)
    r = run([MAC, "display", "auto"], tmp_path, env=env, stdin=subprocess.DEVNULL)
    assert r.returncode == 1 and "needs upgrading" in r.stdout
    assert not plist.exists() and "brew upgrade" not in calls.read_text()


@mac_only
def test_mac_display_auto_upgrade_that_adds_nothing_fails(tmp_path):
    env, calls, plist, _ = fake_auto(tmp_path, has_auto=False)
    env["AWAKE_YES"] = "1"
    r = run([MAC, "display", "auto"], tmp_path, env=env)
    assert r.returncode == 1 and "still has no auto mode" in r.stdout
    assert "brew upgrade --fetch-HEAD" in calls.read_text() and not plist.exists()


@mac_only
def test_mac_display_auto_removes_item_that_does_not_start(tmp_path):
    env, _, plist, _ = fake_auto(tmp_path, starts=False)
    r = run([MAC, "display", "auto"], tmp_path, env=env)
    assert r.returncode == 1 and "did not start" in r.stdout and not plist.exists()


@mac_only
@pytest.mark.parametrize("args", [["display", "off"], ["display", "auto", "off"]])
def test_mac_display_off_ends_auto_mode(tmp_path, args):
    env, calls, plist, up = fake_auto(tmp_path)
    assert run([MAC, "display", "auto"], tmp_path, env=env).returncode == 0
    r = run([MAC, *args], tmp_path, env=env)
    assert r.returncode == 0, r.stdout
    assert not plist.exists() and not up.exists() and "launchctl bootout" in calls.read_text()


@mac_only
def test_mac_display_status_installed_but_not_running(tmp_path):
    env, _, plist, _ = fake_auto(tmp_path)
    plist.parent.mkdir(parents=True)
    plist.write_text("x")
    assert "installed but not running" in run([MAC, "display", "status"], tmp_path, env=env).stdout


@mac_only
def test_mac_display_auto_bad_argument(tmp_path):
    r = run([MAC, "display", "auto", "bogus"], tmp_path)
    assert r.returncode == 1 and "usage: awake display auto" in r.stdout


@mac_only
def test_mac_on_reports_managed_screen_saver(tmp_path):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "defaults").write_text('#!/bin/sh\ncase "$*" in *managed*) echo 300;; *"-currentHost read"*) echo 0;; esac\n')
    (fake / "caffeinate").write_text("#!/bin/sh\nexit 1\n")
    for name in ("killall", "pgrep"):
        (fake / name).write_text("#!/bin/sh\nexit 0\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "com.apple.screensaver.plist").write_text("x")
    r = run([MAC, "on"], tmp_path, env={"PATH": f"{fake}:{os.environ['PATH']}"})
    assert "management profile sets the screen saver to start after 300s" in r.stdout


@mac_only
def test_mac_display_auto_again_leaves_it_running(tmp_path):
    env, calls, _, _ = fake_auto(tmp_path)
    assert run([MAC, "display", "auto"], tmp_path, env=env).returncode == 0
    calls.write_text("")
    r = run([MAC, "display", "auto"], tmp_path, env=env)
    assert r.returncode == 0 and "already on" in r.stdout
    log = calls.read_text()
    assert "bootout" not in log and "vdisplay stop" not in log


@mac_only
def test_mac_display_auto_off_leaves_always_on_display(tmp_path):
    env, calls, _, _ = fake_auto(tmp_path)
    assert run([MAC, "display", "auto", "off"], tmp_path, env=env).returncode == 0
    log = calls.read_text() if calls.exists() else ""
    assert "vdisplay stop" not in log and "brew" not in log


@mac_only
def test_mac_display_auto_menu_item(tmp_path):
    env, _, _, _ = fake_auto(tmp_path)
    assert run([MAC, "display", "auto"], tmp_path, env=env).returncode == 0
    out = run([MAC, "_menu"], tmp_path, env=env).stdout
    assert "Turn off display auto mode" in out and "Remove virtual display" not in out


@mac_only
def test_mac_display_auto_prints_nothing_stray_while_starting(tmp_path):
    env, _, _, up = fake_auto(tmp_path)
    vd = tmp_path / "fakebin" / "vdisplay"
    seen = tmp_path / "seen"
    # The first status after the start still says "starting", so the wait loop goes round again.
    vd.write_text(vd.read_text().replace('status) if [ -f "%s" ]; then' % up,
        'status) if [ -f "%s" ] && [ ! -f "%s" ]; then touch "%s"; echo "vdisplay: running (pid 1), auto mode"; '
        'echo "  virtual display off: starting"; exit 3; fi\n          if [ -f "%s" ]; then' % (up, seen, seen, up)))
    r = run([MAC, "display", "auto"], tmp_path, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert seen.exists() and "st=" not in r.stdout


# ---- macOS pause / resume ----
@pytest.fixture
def paused_mac(tmp_path):
    """Fake caffeinate/osascript (real processes with those names), defaults and a stateful launchctl."""
    cc = shutil.which("cc")
    if not cc:
        pytest.skip("needs a C compiler")
    env, log = fake_system(tmp_path)
    fake = tmp_path / "fakebin"
    src = tmp_path / "p.c"
    src.write_text('#include <stdio.h>\n#include <string.h>\n#include <unistd.h>\n'
                   'int main(int c,char**v){for(int i=1;i<c;i++)if(!strcmp(v[i],"check")){puts("ok");return 0;}'
                   'sleep(90);return 0;}\n')
    for name in ("caffeinate", "osascript"):
        (fake / name).unlink(missing_ok=True)
        subprocess.run([cc, str(src), "-o", str(fake / name)], check=True)
    loaded = tmp_path / "agent-loaded"
    (fake / "launchctl").write_text(f"""#!/bin/sh
case "$1" in
  bootstrap) touch "{loaded}";;
  bootout) rm -f "{loaded}";;
  print) [ -e "{loaded}" ] || exit 1; echo "  pid = 4242";;
esac
exit 0
""")
    for name in ("pgrep", "open"):
        (fake / name).write_text("#!/bin/sh\nexit 0\n")
    caps = tmp_path / "caps"
    caps.write_text("CPU Graphics Audio Network")
    (fake / "pmset").write_text(f'#!/bin/sh\necho "Current System Capabilities are: $(cat "{caps}")"\n')
    for f in fake.iterdir():
        f.chmod(0o755)

    class Mac:
        d = tmp_path / ".awake"
        agent = loaded
        capabilities = caps
        tmp = tmp_path
        environ = env
        plist = tmp_path / "Library" / "LaunchAgents" / "com.jrmma412.awake.agent.plist"

        def __call__(self, *args):
            return run([MAC, *args], tmp_path, env=env)

        def on(self, name):
            f = self.d / name
            if not f.exists():
                return False
            try:
                os.kill(int(f.read_text()), 0)
                return True
            except (OSError, ValueError):
                return False

        def wait(self, cond, secs=15):
            end = time.time() + secs
            while time.time() < end:
                if cond():
                    return True
                time.sleep(0.2)
            return False

    mac = Mac()
    yield mac
    for name in ("pid", "jiggle.pid", "pause.pid"):
        if mac.on(name):
            os.kill(int((mac.d / name).read_text()), signal.SIGKILL)
    (mac.d / "pause").unlink(missing_ok=True)


@mac_only
def test_mac_pause_stops_everything_and_resume_keeps_the_end_times(paused_mac):
    m = paused_mac
    assert m("all", "random", "8h").returncode == 0
    keep_end = int((m.d / "until").read_text())
    jig_end = int((m.d / "jiggle.until").read_text())
    time.sleep(1.1)
    r = m("pause", "1h")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "paused until" in r.stdout and "keep-awake (until" in r.stdout and "agent mode" in r.stdout
    assert not m.on("pid") and not m.on("jiggle.pid") and not m.agent.exists()
    assert m.plist.exists() and m.on("pause.pid")
    st = m("status").stdout
    assert "agent mode: paused" in st and "paused until" in st and "run 'awake agent' again" not in st
    r = m("resume")
    assert r.returncode == 0, r.stdout + r.stderr
    assert m.on("pid") and m.on("jiggle.pid") and m.agent.exists()
    assert (m.d / "jiggle.mode").read_text().strip() == "random"
    assert abs(int((m.d / "until").read_text()) - keep_end) <= 1
    assert abs(int((m.d / "jiggle.until").read_text()) - jig_end) <= 1
    assert not (m.d / "pause").exists()


@mac_only
def test_mac_pause_resumes_by_itself_and_only_what_was_on(paused_mac):
    m = paused_mac
    assert m("on").returncode == 0
    assert m("pause", "2s").returncode == 0 and not m.on("pid")
    assert m.wait(lambda: m.on("pid")), (m.d / "pause.log").read_text()
    assert not m.on("jiggle.pid") and not m.agent.exists() and not (m.d / "until").exists()
    assert not (m.d / "pause").exists() and not (m.d / "pause.error").exists()


@mac_only
def test_mac_pause_longer_than_the_timer_leaves_it_off(paused_mac):
    m = paused_mac
    assert m("on", "2s").returncode == 0
    r = m("pause", "4s")
    assert "nothing (the timers end before the pause does)" in r.stdout, r.stdout
    assert m.wait(lambda: not (m.d / "pause").exists())
    assert not m.on("pid")
    assert "ran out during the pause" in (m.d / "pause.log").read_text()


@mac_only
@pytest.mark.parametrize("args", [("off",), ("all", "off"), ("jiggle", "off"), ("agent", "off")])
def test_mac_pause_is_cancelled_by_turning_things_off(paused_mac, args):
    m = paused_mac
    assert m("all").returncode == 0 and m("pause", "1h").returncode == 0
    r = m(*args)
    assert "pause cancelled" in r.stdout, r.stdout + r.stderr
    assert not (m.d / "pause").exists() and not m.on("pid") and not m.on("jiggle.pid")
    # agent mode comes back unless the command removes it
    removes = "agent" in args or "all" in args
    assert m.agent.exists() != removes and m.plist.exists() != removes
    assert "has been restarted" in r.stdout
    assert "paused" not in m("status").stdout
    assert "not paused" in m("resume").stdout and not m.on("pid")


@mac_only
def test_mac_pause_again_keeps_what_was_on(paused_mac):
    m = paused_mac
    assert m("all").returncode == 0 and m("pause", "1h").returncode == 0
    first = (m.d / "pause").read_text().split()
    r = m("pause", "2h")
    assert r.returncode == 0, r.stdout + r.stderr
    second = (m.d / "pause").read_text().split()
    assert second[1:] == first[1:] and int(second[0]) > int(first[0])
    assert m("_resume").returncode == 0 and (m.d / "pause").exists()   # not due: stays paused
    assert m("pause", "off").returncode == 0
    assert m.on("pid") and m.on("jiggle.pid") and m.agent.exists()


@mac_only
def test_mac_interrupted_pause_can_still_be_resumed(paused_mac):
    m = paused_mac
    assert m("all").returncode == 0 and m("pause", "1h").returncode == 0
    os.kill(int((m.d / "pause.pid").read_text()), signal.SIGKILL)   # as a restart would
    assert m.wait(lambda: not m.on("pause.pid"))
    assert "pause: not finished" in m("status").stdout
    assert m("resume").returncode == 0 and m.on("pid") and m.on("jiggle.pid")


@mac_only
def test_mac_pause_with_nothing_on_or_bad_time(paused_mac):
    m = paused_mac
    r = m("pause", "1h")
    assert r.returncode == 0 and "nothing to pause" in r.stdout and not (m.d / "pause").exists()
    for args in (("pause",), ("pause", "2x"), ("pause", "1h", "extra")):
        r = m(*args)
        assert r.returncode == 1 and "usage: awake pause" in r.stdout, r.stdout


@mac_only
def test_mac_off_during_an_automatic_resume_wins(paused_mac):
    m = paused_mac
    assert m("all").returncode == 0 and m("pause", "2s").returncode == 0
    end = time.time() + 20
    while (m.d / "pause").exists() and time.time() < end:
        time.sleep(0.02)
    r = m("all", "off")   # the resume has claimed the pause and is still working
    assert r.returncode == 0, r.stdout + r.stderr
    time.sleep(3)
    assert not m.on("pid") and not m.on("jiggle.pid") and not m.agent.exists()


@mac_only
def test_mac_resume_waits_for_a_real_wake(paused_mac):
    m = paused_mac
    assert m("on").returncode == 0
    m.capabilities.write_text("CPU Network")   # Power Nap
    assert m("pause", "1s").returncode == 0
    time.sleep(5)
    assert (m.d / "pause").exists() and not m.on("pid")
    m.capabilities.write_text("CPU Graphics Audio Network")
    assert m.wait(lambda: m.on("pid"))


@mac_only
def test_mac_new_pause_drops_an_unfinished_one(paused_mac):
    m = paused_mac
    assert m("on").returncode == 0 and m("pause", "1h").returncode == 0
    os.kill(int((m.d / "pause.pid").read_text()), signal.SIGKILL)
    assert m.wait(lambda: not m.on("pause.pid"))
    (m.d / "pause").write_text("1 0 - normal 0\n")   # a leftover, as after a restart
    (m.d / "jiggle.pid").unlink(missing_ok=True)
    m.agent.touch()
    m.plist.parent.mkdir(parents=True, exist_ok=True)
    m.plist.write_text("x")
    r = m("pause", "1h")
    assert "dropped an earlier pause" in r.stdout, r.stdout
    assert (m.d / "pause").read_text().split()[1:] == ["-", "-", "normal", "1"]


@mac_only
def test_mac_failed_resume_can_be_retried(paused_mac):
    m = paused_mac
    assert m("on").returncode == 0 and m("pause", "1h").returncode == 0
    caffeinate = m.tmp / "fakebin" / "caffeinate"
    good = caffeinate.read_bytes()
    caffeinate.write_text("#!/bin/sh\nexit 1\n")
    r = m("resume")
    assert r.returncode == 1 and "did not come back" in r.stdout, r.stdout
    assert "pause: not finished" in m("status").stdout
    caffeinate.write_bytes(good)
    assert m("resume").returncode == 0 and m.on("pid") and not (m.d / "pause").exists()


@mac_only
def test_mac_resumed_timer_does_not_wake_the_display(paused_mac):
    m = paused_mac
    assert m("on", "8h").returncode == 0 and m("pause", "1h").returncode == 0
    assert m("resume").returncode == 0
    args = subprocess.run(["ps", "-p", (m.d / "pid").read_text().strip(), "-o", "args="],
                          capture_output=True, text=True).stdout
    assert " -dims -t " in args, args


@mac_only
def test_mac_menu_does_not_claim_a_stopped_agent_is_on(paused_mac):
    m = paused_mac
    assert m("agent").returncode == 0
    m.agent.unlink()
    assert "Agent mode: installed but not running" in m("_menu").stdout


@mac_only
def test_mac_failed_automatic_resume_is_not_retried(paused_mac):
    m = paused_mac
    assert m("on").returncode == 0 and m("pause", "2s").returncode == 0
    watcher = int((m.d / "pause.pid").read_text())
    (m.tmp / "fakebin" / "caffeinate").write_text("#!/bin/sh\nexit 1\n")

    def gone():
        return subprocess.run(["ps", "-p", str(watcher)], capture_output=True).returncode != 0

    assert m.wait(gone), (m.d / "pause.log").read_text()
    assert (m.d / "pause.log").read_text().count("did not come back") == 1
    assert "pause: not finished" in m("status").stdout


# ---- macOS: keep the screen awake while the virtual display is on ----
def fake_ks(tmp_path, mode="always", on=True):
    """Fake vdisplay (always-on or auto-mode output, flipped by the 'on' file), caffeinate (logs its
    start, sleeps until killed), launchctl and brew. Nothing real is touched."""
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    onf = tmp_path / "vd-on"
    up = tmp_path / "auto-up"
    if on:
        onf.write_text("")
    if mode == "auto":
        status = f'''if [ -f "{up}" ]; then echo "vdisplay: running (pid 1), auto mode"
  if [ -f "{onf}" ]; then echo "  virtual display on: lid closed"; exit 0; fi
  echo "  virtual display off: a physical monitor is connected"; exit 3; fi
echo "vdisplay: not running"; exit 1'''
    else:
        status = f'''if [ -f "{onf}" ]; then echo "vdisplay: running (pid 1)"; echo '  display id 17, 1920x1080 @ 60Hz, name "vdisplay"'; exit 0; fi
echo "vdisplay: not running"; exit 1'''
    (fake / "vdisplay").write_text(f"""#!/bin/sh
echo "vdisplay $*" >> "{calls}"
case "$1" in
  --help) echo "vdisplay auto [options]";;
  stop) rm -f "{up}";;
  status) {status};;
esac
""")
    (fake / "caffeinate").write_text(f'#!/bin/sh\necho "caffeinate $$ $*" >> "{calls}"\nexec sleep 3141\n')
    start = f'[ "$1" = bootstrap ] && touch "{up}"'
    (fake / "launchctl").write_text(f'#!/bin/sh\necho "launchctl $*" >> "{calls}"\n{start}\nexit 0\n')
    (fake / "brew").write_text(f'#!/bin/sh\necho "brew $*" >> "{calls}"\nexit 0\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    la = tmp_path / "Library" / "LaunchAgents"
    return {"PATH": f"{fake}:{os.environ['PATH']}", "AWAKE_KEEP_INTERVAL": "0.2"}, calls, onf, la / "com.jrmma412.awake.keepscreen.plist"


def caffeinates(calls):
    return [l for l in (calls.read_text().splitlines() if calls.exists() else []) if l.startswith("caffeinate")]


def alive_caffeinate_count(tmp_path):
    out = subprocess.run(["pgrep", "-f", "sleep 3141"], capture_output=True, text=True).stdout   # the fake caffeinate's own process
    return len(out.split())


def start_keep(tmp_path, env):
    e = awake_env(tmp_path, env)
    e["PATH"] = guard_launchctl(tmp_path, e["PATH"])
    return subprocess.Popen([str(MAC), "_keep_screen"], env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def wait_for(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@mac_only
@pytest.mark.parametrize("mode", ["always", "auto"])
def test_mac_keep_screen_holds_only_while_display_on(tmp_path, mode):
    env, calls, onf, _ = fake_ks(tmp_path, mode)
    if mode == "auto":
        (tmp_path / "auto-up").write_text("")
    p = start_keep(tmp_path, env)
    try:
        assert wait_for(lambda: len(caffeinates(calls)) == 1)
        assert "-d" in caffeinates(calls)[0].split()
        time.sleep(1)                                 # several rounds: still exactly one holder
        assert len(caffeinates(calls)) == 1
        onf.unlink()                                  # display goes off -> holder released
        assert wait_for(lambda: alive_caffeinate_count(tmp_path) == 0)
        onf.write_text("")                            # and back on -> a new holder
        assert wait_for(lambda: len(caffeinates(calls)) == 2)
    finally:
        p.terminate()
        p.wait(timeout=10)
    assert wait_for(lambda: alive_caffeinate_count(tmp_path) == 0)   # exit releases the holder


@mac_only
def test_mac_keep_screen_idle_when_display_off(tmp_path):
    env, calls, _, _ = fake_ks(tmp_path, "auto", on=False)
    (tmp_path / "auto-up").write_text("")             # auto mode running, virtual display off
    p = start_keep(tmp_path, env)
    try:
        time.sleep(1.2)
        assert caffeinates(calls) == []
    finally:
        p.terminate()
        p.wait(timeout=10)


@mac_only
def test_mac_keep_screen_second_copy_does_not_double_hold(tmp_path):
    env, calls, _, _ = fake_ks(tmp_path)
    p = start_keep(tmp_path, env)
    try:
        assert wait_for(lambda: len(caffeinates(calls)) == 1)
        r = run([MAC, "_keep_screen"], tmp_path, env=env)
        assert "already running" in r.stdout
        assert len(caffeinates(calls)) == 1
    finally:
        p.terminate()
        p.wait(timeout=10)


@mac_only
@pytest.mark.parametrize("cmd,mode", [(["display", "on"], "always"), (["display", "auto"], "auto")])
def test_mac_display_on_and_auto_install_keepscreen_item(tmp_path, cmd, mode):
    env, calls, _, plist = fake_ks(tmp_path, mode, on=(mode == "always"))
    run([MAC, *cmd], tmp_path, env=env)
    text = plist.read_text()
    assert "<string>_keep_screen</string>" in text and "RunAtLoad" in text and "KeepAlive" in text and "Aqua" in text
    assert subprocess.run(["plutil", "-lint", str(plist)], capture_output=True).returncode == 0
    assert "launchctl bootstrap" in calls.read_text()
    assert "kept awake while the virtual display is on" in run([MAC, "display", "status"], tmp_path, env=env).stdout
    assert "kept awake while the virtual display is on" in run([MAC, "status"], tmp_path, env=env).stdout


@mac_only
@pytest.mark.parametrize("on_cmd,off_cmd,mode", [(["display", "on"], ["display", "off"], "always"),
                                                 (["display", "auto"], ["display", "off"], "auto"),
                                                 (["display", "auto"], ["display", "auto", "off"], "auto")])
def test_mac_display_off_removes_keepscreen_item(tmp_path, on_cmd, off_cmd, mode):
    env, calls, _, plist = fake_ks(tmp_path, mode, on=(mode == "always"))
    run([MAC, *on_cmd], tmp_path, env=env)
    assert plist.exists()
    run([MAC, *off_cmd], tmp_path, env=env)
    assert not plist.exists()
    assert f"launchctl bootout gui/{os.getuid()}/com.jrmma412.awake.keepscreen" in calls.read_text()


@mac_only
def test_mac_keepscreen_opt_out_is_respected(tmp_path):
    env, calls, _, plist = fake_ks(tmp_path)
    r = run([MAC, "display", "keepscreen", "off"], tmp_path, env=env)
    assert "keepscreen OFF" in r.stdout
    run([MAC, "display", "on"], tmp_path, env=env)
    assert not plist.exists()
    assert "keepscreen: OFF" in run([MAC, "display", "keepscreen", "status"], tmp_path, env=env).stdout
    run([MAC, "display", "keepscreen", "on"], tmp_path, env=env)      # back on, and the display is on now
    assert plist.exists()
    assert "keepscreen: ON" in run([MAC, "display", "keepscreen"], tmp_path, env=env).stdout
    assert run([MAC, "display", "keepscreen", "bogus"], tmp_path, env=env).returncode == 1


@mac_only
def test_mac_auto_off_keeps_item_for_always_on_display(tmp_path):
    env, calls, _, plist = fake_ks(tmp_path, "auto", on=False)
    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "sh.brew.vdisplay.plist").write_text("x")               # always-on login item present
    plist.write_text("x")
    run([MAC, "display", "auto", "off"], tmp_path, env=env)
    assert plist.exists()
