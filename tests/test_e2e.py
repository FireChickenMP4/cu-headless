#!/usr/bin/env python3
"""End-to-end tests for cu-headless on an isolated display (:97) and temp state/cache."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CU = str(ROOT / "cu-headless")
DISPLAY = ":97"


def run_cu(
    args: list[str],
    env: dict,
    stdin: str | None = None,
    check: bool = True,
    timeout: float = 25,
) -> subprocess.CompletedProcess:
    r = subprocess.run(
        [CU, *args],
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and r.returncode != 0:
        raise AssertionError(f"cu {' '.join(args)} failed rc={r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")
    return r


def main():
    tmp = Path(tempfile.mkdtemp(prefix="cu-e2e-"))
    env = os.environ.copy()
    env["CU_STATE_DIR"] = str(tmp / "state")
    env["CU_CACHE_DIR"] = str(tmp / "cache")
    env["LC_ALL"] = "C.UTF-8"
    started = False
    start_stderr = ""
    tracked_pids: list[int] = []

    def track_pid(launch_stdout: str):
        m = re.search(r"launched pid=(\d+):", launch_stdout)
        if m:
            tracked_pids.append(int(m.group(1)))

    def cleanup_pid(pid: int):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                if os.getpgid(pid) == pid:
                    os.killpg(pid, sig)
                else:
                    os.kill(pid, sig)
            except OSError:
                return
            if sig == signal.SIGTERM:
                time.sleep(0.2)

    try:
        # 1. doctor
        doc = json.loads(run_cu(["doctor", "--json"], env).stdout)
        for name, item in doc["groups"]["core"]["items"].items():
            assert item["ok"], f"missing core tool: {name}"
        assert doc["python"]["PIL"]["ok"], "Pillow missing"
        assert doc["python"]["gi.Atspi"]["ok"], "gi.Atspi missing"
        print("[OK] doctor")

        # 2. start (no -s -> random hash session) & auto-attach status (verify xauth 0600 cookie)
        r_start = run_cu(["start", "--display", DISPLAY, "--size", "1280x800"], env)
        started = True
        start_stderr = r_start.stderr
        m_sess = re.search(r"session=(s-[0-9a-f]{6})\b", r_start.stdout)
        assert m_sess, f"expected random hash session id (s-<6hex>): {r_start.stdout}"
        primary_sess = m_sess.group(1)
        assert "a11y=on" in r_start.stdout, r_start.stdout
        st_out = run_cu(["status"], env).stdout
        assert f"session={primary_sess}" in st_out and f"display={DISPLAY}" in st_out and "a11y=on" in st_out, st_out
        state_file = tmp / f"state/sessions/{primary_sess}/state.json"
        state = json.loads(state_file.read_text(encoding="utf-8"))
        pids = {
            k: state.get(k)
            for k in ("xvfb_pid", "openbox_pid", "dbus_pid", "atspi_launcher_pid", "atspi_registry_pid")
        }
        assert all(pids.values()), f"missing daemon pids: {pids}"
        if shutil.which("xauth"):
            xauth_path = Path(state["xauth_file"])
            assert xauth_path.is_file() and (xauth_path.stat().st_mode & 0o777) == 0o600
            # Negative auth check: connecting without the cookie must fail
            bad_env = os.environ.copy()
            bad_env["DISPLAY"] = DISPLAY
            bad_env["XAUTHORITY"] = "/dev/null"
            r_noauth = subprocess.run(
                ["xdotool", "getdisplaygeometry"],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            assert r_noauth.returncode != 0, f"expected xauth to reject /dev/null cookie: {r_noauth.stdout}"
        # Mismatched start options on an already-running named session must fail loudly
        r_conflict = run_cu(["-s", primary_sess, "start", "--size", "800x600"], env, check=False)
        assert r_conflict.returncode != 0 and "restart" in r_conflict.stderr, r_conflict.stderr
        # Verify private runtime_dir (0700), private dbus_sock inside runtime_dir, and allowlist env hygiene
        rt_dir = Path(state["runtime_dir"])
        assert rt_dir.is_dir() and (rt_dir.stat().st_mode & 0o777) == 0o700, rt_dir
        assert Path(state["dbus_sock"]).parent == rt_dir, state["dbus_sock"]
        env_probe_file = tmp / "env-probe.json"
        env_file = tmp / "extra.env"
        env_file.write_text("FROM_FILE=file_val\nOVERRIDE_ME=from_file\n", encoding="utf-8")
        env_with_creds = dict(env)
        env_with_creds["SSH_AUTH_SOCK"] = "/tmp/fake-ssh-agent.sock"
        env_with_creds["PULSE_SERVER"] = "unix:/tmp/fake-pulse"
        env_with_creds["OPENAI_API_KEY"] = "sk-fake-secret"
        env_with_creds["STEAM_COMPAT_TEST"] = "inherited_val"
        env_with_creds["OVERRIDE_ME"] = "from_inherit"
        run_cu(
            [
                "launch",
                "--inherit-env",
                "STEAM_COMPAT_*",
                "--inherit-env",
                "OVERRIDE_ME",
                "--env-file",
                str(env_file),
                "--env",
                "EXPLICIT_OK=yes",
                "--env",
                "OVERRIDE_ME=from_cli",
                sys.executable,
                "-c",
                (
                    "import json, os, pathlib; "
                    f"pathlib.Path({str(env_probe_file)!r}).write_text(json.dumps({{"
                    "'ssh': os.environ.get('SSH_AUTH_SOCK'), "
                    "'pulse': os.environ.get('PULSE_SERVER'), "
                    "'secret': os.environ.get('OPENAI_API_KEY'), "
                    "'explicit': os.environ.get('EXPLICIT_OK'), "
                    "'inherited': os.environ.get('STEAM_COMPAT_TEST'), "
                    "'from_file': os.environ.get('FROM_FILE'), "
                    "'override': os.environ.get('OVERRIDE_ME'), "
                    "'xdg': os.environ.get('XDG_RUNTIME_DIR')"
                    "}))"
                ),
            ],
            env_with_creds,
        )
        probe_deadline = time.time() + 3.0
        while not env_probe_file.exists() and time.time() < probe_deadline:
            time.sleep(0.1)
        assert env_probe_file.exists(), "env probe did not run"
        env_probe = json.loads(env_probe_file.read_text(encoding="utf-8"))
        assert env_probe["ssh"] is None and env_probe["pulse"] is None and env_probe["secret"] is None, env_probe
        assert env_probe["explicit"] == "yes", env_probe
        assert env_probe["inherited"] == "inherited_val", env_probe
        assert env_probe["from_file"] == "file_val", env_probe
        assert env_probe["override"] == "from_cli", env_probe
        assert env_probe["xdg"] == str(rt_dir), env_probe
        # Strict option validation on status/ls/doctor (including trailing -s hint without double parens)
        r_trail_s = run_cu(["status", "-s", "foo"], env, check=False)
        assert r_trail_s.returncode != 0 and "; pass -s/--session before the subcommand)" in r_trail_s.stderr, r_trail_s.stderr
        assert ") (" not in r_trail_s.stderr, r_trail_s.stderr
        assert run_cu(["ls", "--bogus"], env, check=False).returncode != 0
        assert run_cu(["doctor", "--bogus"], env, check=False).returncode != 0
        print("[OK] start + status + 5 daemons + xauth (neg check) + iso_env + strict opts")

        # Hard-assert required CI toolkits so runner image drift cannot turn into silent skips
        if os.environ.get("CI"):
            for req_bin in ("zenity", "mousepad", "chromium"):
                assert shutil.which(req_bin), f"CI requires {req_bin!r} on PATH"

        # 3. Invalid restart arguments must not stop the running desktop; bare restart preserves config
        r_bad_restart = run_cu(["restart", "--size", "0x0"], env, check=False)
        assert r_bad_restart.returncode != 0
        assert "running" in run_cu(["status"], env).stdout
        r_re = run_cu(["restart"], env)
        assert f"display={DISPLAY}" in r_re.stdout and "1280x800" in r_re.stdout and "a11y=on" in r_re.stdout, r_re.stdout
        state = json.loads(state_file.read_text(encoding="utf-8"))
        pids = {
            k: state.get(k)
            for k in ("xvfb_pid", "openbox_pid", "dbus_pid", "atspi_launcher_pid", "atspi_registry_pid")
        }
        assert all(pids.values()), f"missing daemon pids after restart: {pids}"

        # Half-dead session (Xvfb killed while other daemons survive): visible in status/sessions, cleaned by start
        run_cu(["-s", "crash", "start", "--size", "800x600"], env)
        crash_state = json.loads((tmp / "state/sessions/crash/state.json").read_text(encoding="utf-8"))
        old_ob_pid = crash_state["openbox_pid"]
        old_dbus_pid = crash_state["dbus_pid"]
        os.kill(crash_state["xvfb_pid"], signal.SIGKILL)
        time.sleep(0.25)
        crash_st = run_cu(["-s", "crash", "status"], env).stdout
        assert "degraded" in crash_st and "dead=xvfb" in crash_st, crash_st
        crash_list = json.loads(run_cu(["sessions", "--json"], env).stdout)
        crash_entry = next((s for s in crash_list if s["session"] == "crash"), None)
        assert crash_entry and crash_entry["healthy"] is False and "xvfb" in crash_entry["dead"], crash_list
        run_cu(["-s", "crash", "start", "--size", "800x600"], env)
        time.sleep(0.15)
        for old_label, old_pid in (("openbox", old_ob_pid), ("dbus", old_dbus_pid)):
            try:
                os.kill(old_pid, 0)
                raise AssertionError(f"leaked old {old_label} pid={old_pid} after restarting half-dead session")
            except OSError:
                pass
        assert "running" in run_cu(["-s", "crash", "status"], env).stdout
        run_cu(["-s", "crash", "stop", "--purge"], env)
        print("[OK] restart preserves config + half-dead session visible and cleaned")

        # 4. GTK4 (zenity): launch -> ax -> type CJK -> clip get -> click --ref OK closes dialog
        r_zen = run_cu(
            ["launch", "--wait", "zenity", "--entry", "--title=cu-e2e-gtk4", "--text=Input"],
            env,
        )
        assert "cu-e2e-gtk4" in r_zen.stdout, r_zen.stdout
        ax_raw = ""
        ok_ref = None
        ok_entry = None
        entry_ref = None
        entry_item = None
        deadline = time.time() + 5.0
        while time.time() < deadline:
            ax_raw = run_cu(["ax", "--window", "cu-e2e-gtk4", "--interactive", "--json"], env).stdout
            ax_data = json.loads(ax_raw)
            for ref_id, entry in ax_data["refs"].items():
                if entry.get("role") in ("button", "push button") and entry.get("name") == "OK":
                    ok_ref = int(ref_id)
                    ok_entry = entry
                elif entry.get("role") in ("text", "entry") and entry.get("bbox_valid"):
                    entry_ref = int(ref_id)
                    entry_item = entry
            if ok_ref is not None and entry_ref is not None:
                break
            time.sleep(0.25)
        assert ok_ref is not None and ok_entry is not None, f"OK button not found in AT-SPI tree: {ax_raw}"
        assert ok_entry.get("bbox_valid") and ok_entry.get("center"), f"expected reconstructed GTK4 coords: {ok_entry}"
        zen_wins = json.loads(run_cu(["ls", "--json"], env).stdout)
        zw = next(w for w in zen_wins if "cu-e2e-gtk4" in w.get("title", ""))
        for label, item in (("OK", ok_entry), ("entry", entry_item)):
            if item is None:
                continue
            bx, by, bw, bh = item["bbox"]
            assert (
                zw["x"] <= bx and bx + bw <= zw["x"] + zw["width"]
                and zw["y"] <= by and by + bh <= zw["y"] + zw["height"]
            ), f"GTK4 {label} bbox {item['bbox']} outside X11 window {zw}"
        assert entry_ref is not None, f"GTK4 entry widget with reconstructed coords not found: {ax_raw}"

        # Click the smaller GTK4 entry widget by reconstructed coords before typing
        r_ent = run_cu(["click", "--ref", str(entry_ref)], env)
        assert "at " in r_ent.stdout, r_ent.stdout
        run_cu(["type", "hello 中文测试 42"], env)
        time.sleep(0.15)
        run_cu(["key", "ctrl+a", "ctrl+c"], env)
        time.sleep(0.15)
        got = run_cu(["clip", "get"], env).stdout
        assert got == "hello 中文测试 42", f"clip mismatch: {got!r}"

        # Move then click OK via reconstructed GTK4 global screen coordinates
        r_mv = run_cu(["move", "--ref", str(ok_ref)], env)
        assert r_mv.stdout.startswith("moved "), r_mv.stdout
        r_ok = run_cu(["click", "--ref", str(ok_ref)], env)
        assert "at " in r_ok.stdout, r_ok.stdout
        time.sleep(0.5)
        assert "(no windows)" in run_cu(["ls"], env).stdout
        print("[OK] GTK4 zenity reconstructed coords (entry+OK in-bounds) + click/move --ref OK")

        # 5. Baseline shot + unchanged diff
        run_cu(["shot"], env)
        unch = run_cu(["shot", "--diff"], env).stdout.strip()
        assert unch.startswith("[unchanged]"), f"expected unchanged, got: {unch}"
        print("[OK] shot --diff [unchanged]")

        # 6. GTK3 (mousepad): ax real screen coords + click --ref File menu + shot --diff --grid + wait --stable
        if shutil.which("mousepad"):
            run_cu(["launch", "--wait", "mousepad"], env)
            run_cu(["wait", "--stable", "--timeout", "5"], env)
            mp_ax = {"refs": {}}
            file_ref = None
            deadline = time.time() + 5.0
            while time.time() < deadline:
                mp_ax = json.loads(run_cu(["ax", "--app", "mousepad", "--interactive", "--json"], env).stdout)
                for ref_id, entry in mp_ax["refs"].items():
                    if entry.get("name", "").strip() == "File" and entry.get("bbox_valid"):
                        file_ref = int(ref_id)
                        break
                if file_ref is not None:
                    break
                time.sleep(0.25)
            assert file_ref is not None, f"mousepad File menu with real screen coords not found: {mp_ax['refs']}"
            mp_wins = json.loads(run_cu(["ls", "--json"], env).stdout)
            mw = next(w for w in mp_wins if "mousepad" in w.get("class", "").lower())
            fbx, fby = mp_ax["refs"][str(file_ref)]["bbox"][:2]
            # Older xdotool (3.20160805 on Ubuntu 24.04) adds 1x Openbox titlebar (~20px) on SSD windows
            assert abs(mw["x"] - fbx) <= 4 and abs(mw["y"] - fby) <= 30, (
                f"mousepad client origin {mw} diverged from AT-SPI File bbox {(fbx, fby)}"
            )

            # Cache already contains mousepad from the lookup loop -> --diff must report [unchanged] ax
            r_ax_unch = run_cu(["ax", "--app", "mousepad", "--interactive", "--diff"], env).stdout.strip()
            assert r_ax_unch == "[unchanged] ax", r_ax_unch

            # Record baseline, save an archival shot with --no-baseline, then open File menu -> --diff and --diff-against
            base_png = tmp / "base_before_menu.png"
            run_cu(["shot", "-o", str(base_png)], env)
            arch_png = tmp / "archival_no_base.png"
            run_cu(["shot", "-o", str(arch_png), "--no-baseline"], env)
            assert arch_png.is_file()
            r_same_against = run_cu(["shot", "--diff-against", str(base_png)], env)
            assert "[unchanged]" in r_same_against.stdout, r_same_against.stdout
            r_same_crop = run_cu(["shot", "--diff-against", str(base_png), "--crop", "0,0,400,300"], env)
            assert "[unchanged]" in r_same_crop.stdout and "crop=0,0,400,300" in r_same_crop.stdout, r_same_crop.stdout
            r_click = run_cu(["click", "--ref", str(file_ref)], env)
            assert "at " in r_click.stdout, r_click.stdout
            r_diff = ""
            diff_deadline = time.time() + 3.0
            while time.time() < diff_deadline:
                time.sleep(0.2)
                r_diff = run_cu(["shot", "--diff", "--grid", "100"], env).stdout.strip()
                if "diff=" in r_diff:
                    break
            assert "diff=" in r_diff and "grid=100px(coords=display)" in r_diff, r_diff
            r_ax_diff = run_cu(["ax", "--app", "mousepad", "--interactive", "--diff"], env).stdout.strip()
            assert r_ax_diff != "[unchanged] ax" and "+ " in r_ax_diff, r_ax_diff
            run_cu(["key", "Escape"], env)
            r_stable = run_cu(["wait", "--stable", "--timeout", "5"], env).stdout.strip()
            assert r_stable.startswith("stable in "), r_stable

            wins = json.loads(run_cu(["ls", "--json"], env).stdout)
            for w in wins:
                run_cu(["close", w["hex"]], env)
                time.sleep(0.2)
            # Close discard dialog if mousepad pops one
            time.sleep(0.3)
            for w in json.loads(run_cu(["ls", "--json"], env).stdout):
                run_cu(["close", w["hex"]], env)
            print("[OK] GTK3 mousepad real coords + click --ref + shot --diff --grid + wait --stable")

        # 7. Chromium (optional if installed): clean title parsing + web AT-SPI button click
        if shutil.which("chromium"):
            prof = tmp / "chrome-prof"
            html = (
                "data:text/html,<title>CU Web Test</title>"
                "<button id=b onclick=\"document.getElementById('out').textContent='CLICKED_OK'\">Hit Me</button>"
                "<div id=out>INIT</div>"
            )
            chr_timeout = "45" if os.environ.get("CI") else "15"
            chr_args = [
                "launch", "--wait", "--timeout", chr_timeout,
                "chromium",
                f"--user-data-dir={prof}",
                "--ozone-platform=x11",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-default-apps",
                "--disable-extensions",
                "--disable-background-networking",
                "--password-store=basic",
                "--force-renderer-accessibility",
                "--window-size=900,600",
            ]
            if os.environ.get("CI"):
                # Ubuntu CI runners restrict unprivileged user namespaces via AppArmor
                chr_args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
            chr_args.append(html)
            r_chr = run_cu(chr_args, env, timeout=65)
            track_pid(r_chr.stdout)
            chr_pid = tracked_pids[-1] if tracked_pids else None
            try:
                chr_ax = {"refs": {}}
                hit_ref = None
                deadline = time.time() + (15.0 if os.environ.get("CI") else 8.0)
                while time.time() < deadline:
                    chr_ax = json.loads(run_cu(["ax", "--app", "Chromium", "--interactive", "--json"], env).stdout)
                    for ref_id, entry in chr_ax["refs"].items():
                        if entry.get("role") in ("button", "push button") and entry.get("name") == "Hit Me" and entry.get("bbox_valid"):
                            hit_ref = int(ref_id)
                            break
                    if hit_ref is not None:
                        break
                    time.sleep(0.3)
                wins = json.loads(run_cu(["ls", "--json"], env).stdout)
                chr_wins = [w for w in wins if "CU Web Test" in w.get("title", "")]
                assert chr_wins, f"Chromium window not found: {wins}"
                host = socket.gethostname()
                assert not host or not chr_wins[0]["title"].startswith(host), f"hostname leaked into title: {chr_wins[0]}"
                for entry in chr_ax["refs"].values():
                    if entry.get("role") in ("panel", "section"):
                        acts = {a.lower() for a in entry.get("actions", [])}
                        assert acts & {"click", "press", "activate", "toggle", "open"}, (
                            f"container noise leaked into refs: {entry}"
                        )
                assert hit_ref is not None, f"Hit Me button not found in Chromium AX: {chr_ax['refs']}"
                run_cu(["click", "--ref", str(hit_ref)], env)
                r_wait_ax = run_cu(["wait", "--ax", "CLICKED_OK", "--app", "Chromium", "--timeout", "4"], env)
                assert "CLICKED_OK" in r_wait_ax.stdout, r_wait_ax.stdout
                for w in chr_wins:
                    run_cu(["close", w["hex"]], env)
                time.sleep(0.4)
            finally:
                if chr_pid is not None:
                    cleanup_pid(chr_pid)
            print("[OK] Chromium clean xprop title + filtered AT-SPI + click --ref updates DOM")

        # 8. Qt6: PyQt6 inline app (required on CI) or fcitx5-configtool locally
        has_pyqt6 = subprocess.run(
            [sys.executable, "-c", "import PyQt6.QtWidgets"],
            capture_output=True,
        ).returncode == 0
        if os.environ.get("CI"):
            assert has_pyqt6, "CI requires python3-pyqt6 to test Qt6 AT-SPI"
        if has_pyqt6:
            qt_script = tmp / "qt6_probe.py"
            qt_script.write_text(
                "import sys\n"
                "from PyQt6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget\n"
                "app = QApplication(sys.argv)\n"
                "w = QWidget()\n"
                "w.setWindowTitle('CU Qt6 Test')\n"
                "w.resize(320, 160)\n"
                "layout = QVBoxLayout(w)\n"
                "lbl = QLabel('QT_INIT')\n"
                "btn = QPushButton('Qt Hit')\n"
                "btn.clicked.connect(lambda: lbl.setText('QT_CLICKED_OK'))\n"
                "layout.addWidget(lbl)\n"
                "layout.addWidget(btn)\n"
                "w.show()\n"
                "sys.exit(app.exec())\n",
                encoding="utf-8",
            )
            r_qt = run_cu(["launch", "--wait", "--timeout", "10", sys.executable, str(qt_script)], env)
            track_pid(r_qt.stdout)
            qt_pid = tracked_pids[-1] if tracked_pids else None
            try:
                qt_ref = None
                qt_ax = {"refs": {}}
                deadline = time.time() + 8.0
                while time.time() < deadline:
                    qt_ax = json.loads(run_cu(["ax", "--window", "CU Qt6 Test", "--interactive", "--json"], env).stdout)
                    for ref_id, entry in qt_ax["refs"].items():
                        if entry.get("role") in ("button", "push button") and entry.get("name") == "Qt Hit" and entry.get("bbox_valid"):
                            qt_ref = int(ref_id)
                            break
                    if qt_ref is not None:
                        break
                    time.sleep(0.25)
                assert qt_ref is not None, f"Qt Hit button not found in Qt6 AX: {qt_ax['refs']}"
                run_cu(["click", "--ref", str(qt_ref)], env)
                qt_after = ""
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    qt_after = run_cu(["ax", "--window", "CU Qt6 Test"], env).stdout
                    if "QT_CLICKED_OK" in qt_after:
                        break
                    time.sleep(0.2)
                assert "QT_CLICKED_OK" in qt_after, f"QT_CLICKED_OK missing after click:\n{qt_after}"
                qt_wins = [w for w in json.loads(run_cu(["ls", "--json"], env).stdout) if "CU Qt6 Test" in w.get("title", "")]
                for w in qt_wins:
                    run_cu(["close", w["hex"]], env)
                time.sleep(0.3)
            finally:
                if qt_pid is not None:
                    cleanup_pid(qt_pid)
            print("[OK] Qt6 PyQt6 auto AT-SPI + click --ref updates QLabel")
        elif shutil.which("fcitx5-configtool"):
            r_qt = run_cu(["launch", "--wait", "--timeout", "10", "fcitx5-configtool"], env)
            track_pid(r_qt.stdout)
            qt_pid = tracked_pids[-1] if tracked_pids else None
            try:
                qt_wins = []
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    wins = json.loads(run_cu(["ls", "--json"], env).stdout)
                    qt_wins = [w for w in wins if "fcitx" in w.get("class", "").lower() or "fcitx" in w.get("title", "").lower()]
                    if qt_wins:
                        break
                    time.sleep(0.25)
                assert qt_wins, "fcitx5-configtool window not found"
                # Reposition inside 1280x800 so bottom Close button is fully visible
                run_cu(["movewin", qt_wins[0]["hex"], "120", "60", "800", "600"], env)
                time.sleep(0.3)
                qt_ax = json.loads(run_cu(["ax", "--app", "fcitx5-config", "--interactive", "--json"], env).stdout)
                qt_roles = {e.get("role") for e in qt_ax["refs"].values()}
                assert "filler" not in qt_roles, f"Qt filler leaked into refs: {qt_roles}"
                close_ref = None
                for ref_id, entry in qt_ax["refs"].items():
                    if entry.get("role") == "button" and entry.get("name") == "Close" and entry.get("bbox_valid"):
                        close_ref = int(ref_id)
                        break
                assert close_ref is not None, f"Close button not found in Qt AX: {qt_ax['refs']}"
                cx, cy = qt_ax["refs"][str(close_ref)]["center"]
                assert 120 <= cx <= 930 and 60 <= cy <= 690, f"Close center not updated after movewin: {(cx, cy)}"
                # Overlay covers mouse events when fcitx5 daemon is absent; AT-SPI Press action closes it directly
                run_cu(["act", str(close_ref), "Press"], env)
                time.sleep(0.5)
                remaining = json.loads(run_cu(["ls", "--json"], env).stdout)
                assert not any("fcitx" in w.get("class", "").lower() or "fcitx" in w.get("title", "").lower() for w in remaining), f"Qt window did not close: {remaining}"
            finally:
                if qt_pid is not None:
                    cleanup_pid(qt_pid)
            print("[OK] Qt6 fcitx5-configtool auto AT-SPI + filtered refs + movewin coords + act Press Close")

        # 9. batch (line DSL + JSON + error reporting)
        r_batch = run_cu(
            ["batch"],
            env,
            stdin='# comment\nclip set "batch-ok"\nsleep 0.05\nclip get\n',
        )
        assert "batch-ok" in r_batch.stdout, r_batch.stdout

        r_batch_json = run_cu(
            ["batch", "--json"],
            env,
            stdin=json.dumps([["clip", "set", "json-ok"], ["clip", "get"]]),
        )
        bj = json.loads(r_batch_json.stdout)
        assert bj["ok"] and bj["steps"][1]["output"] == "json-ok", bj

        r_batch_fail = run_cu(
            ["batch"],
            env,
            stdin="clip set ok\nmove nan 10\nclip get\n",
            check=False,
        )
        assert r_batch_fail.returncode != 0 and "step 2" in r_batch_fail.stderr, r_batch_fail.stderr
        print("[OK] batch line DSL + JSON + error stop")

        # 9b. Python Code Mode (`cu-headless run -` and `from cu_pkg import Session`)
        r_run = run_cu(
            ["run", "-"],
            env,
            stdin=(
                "assert s is not None\n"
                "s.clip_set('code-mode-ok')\n"
                "assert s.clip_get() == 'code-mode-ok'\n"
                "assert isinstance(s.ls(), list)\n"
                "print('CODE_MODE_OK')\n"
            ),
        )
        assert "CODE_MODE_OK" in r_run.stdout, r_run.stdout
        r_api = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
                    "from cu_pkg import Session; "
                    "s = Session.connect(); "
                    "assert s.status()['healthy']; "
                    "print('API_OK')"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "API_OK" in r_api.stdout, r_api.stdout
        print("[OK] Python Code Mode (run - & Session API)")

        # 10. Input edge-case checks + drag + scroll + shot --window/--crop
        run_cu(["drag", "200", "200", "320", "240", "--steps", "4"], env)
        run_cu(["scroll", "-2", "--at", "250,250"], env)
        r_crop = run_cu(["shot", "--crop", "100,100,400,300", "--scale", "0.5", "--grid", "100"], env)
        assert "origin=100,100" in r_crop.stdout and "grid=100px(coords=display)" in r_crop.stdout
        for bad in (
            ["shot", "--scale", "nan"],
            ["shot", "--crop", "-5,0,50,50"],
            ["shot", "--diff", "--window", "0x1"],
            ["movewin", "1", "0", "0", "bad", "100"],
            ["click", "--button", "nope"],
            ["launch", "--timeout"],
            ["launch", "--cwd", "/nonexistent_xyz_cu", "ls"],
            ["click", "--ref", "1", "--nth", "2"],
            ["close", "-1"],
        ):
            rb = run_cu(bad, env, check=False)
            assert rb.returncode != 0, f"expected error for {bad}"
        print("[OK] drag/scroll/crop + invalid arg guards")

        # 11. tmux-style concurrent multi-session isolation (bare start -> new random hash; >=2 requires -s)
        r_second = run_cu(["start", "--size", "800x600"], env)
        m_second = re.search(r"session=(s-[0-9a-f]{6})\b", r_second.stdout)
        assert m_second and m_second.group(1) != primary_sess, r_second.stdout
        second_sess = m_second.group(1)
        r_ambig = run_cu(["ls"], env, check=False)
        assert r_ambig.returncode != 0 and "multiple active sessions" in r_ambig.stderr, r_ambig.stderr

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_alpha = pool.submit(run_cu, ["-s", "alpha", "start", "--size", "800x600"], env)
            f_beta = pool.submit(run_cu, ["-s", "beta", "start", "--size", "800x600"], env)
            f_alpha.result()
            f_beta.result()
        sessions = json.loads(run_cu(["sessions", "--json"], env).stdout)
        by_name = {s["session"]: s for s in sessions}
        assert {primary_sess, second_sess, "alpha", "beta"}.issubset(by_name.keys()), sessions
        assert len({by_name[k]["display"] for k in (primary_sess, second_sess, "alpha", "beta")}) == 4
        run_cu(["-s", "alpha", "clip", "set", "from-alpha"], env)
        run_cu(["-s", "beta", "clip", "set", "from-beta"], env)
        assert run_cu(["-s", "alpha", "clip", "get"], env).stdout == "from-alpha"
        assert run_cu(["-s", "beta", "clip", "get"], env).stdout == "from-beta"
        print("[OK] tmux-style multi-session (random hash + ambiguous fail-fast + alpha/beta)")

        # 12. Normal stop leaves cache; stop --all --purge cleans active, cache-only, and corrupt orphan dirs
        run_cu(["-s", "alpha", "stop"], env)
        assert not (tmp / "state/sessions/alpha").exists()
        assert (tmp / "cache/sessions/alpha").is_dir()
        orphan_state_dir = tmp / "state/sessions/orphan"
        orphan_cache_dir = tmp / "cache/sessions/orphan"
        orphan_state_dir.mkdir(parents=True, exist_ok=True)
        orphan_cache_dir.mkdir(parents=True, exist_ok=True)
        (orphan_state_dir / "state.json").write_text("{bad", encoding="utf-8")
        run_cu(["stop", "--all", "--purge"], env)
        started = False
        time.sleep(0.2)
        for name, pid in pids.items():
            try:
                os.kill(pid, 0)
                raise AssertionError(f"daemon still alive after stop: {name}={pid}")
            except OSError:
                pass
        assert not state_file.exists()
        assert not (tmp / "cache/sessions/alpha").exists()
        assert not orphan_state_dir.exists()
        assert not orphan_cache_dir.exists()
        assert not (tmp / f"cache/sessions/{primary_sess}").exists()
        assert not (tmp / f"cache/sessions/{second_sess}").exists()
        assert not Path("/tmp/.X97-lock").exists()
        assert not Path("/tmp/.X11-unix/X97").exists()
        assert not (tmp / f"cache/sessions/{primary_sess}/run/dbus-97.sock").exists()
        assert not (tmp / f"cache/sessions/{primary_sess}/xauth").exists()
        assert json.loads(run_cu(["sessions", "--json"], env).stdout) == []
        print("[OK] stop --all --purge cleaned active, cache-only, orphan dirs, and sockets")
        print("[DONE] all e2e checks passed")
    except Exception:
        if started:
            print("=== E2E FAILURE DIAGNOSTICS ===", file=sys.stderr)
            if start_stderr.strip():
                print(f"--- START STDERR ---\n{start_stderr.strip()}", file=sys.stderr)
            for name in ("xvfb", "openbox", "atspi", "app"):
                try:
                    r_log = run_cu(["logs", name, "-n", "30"], env, check=False)
                    out = r_log.stdout.strip()
                    if out and out != "(no log)":
                        print(f"--- LOG {name} ---\n{out}", file=sys.stderr)
                except Exception as log_err:
                    print(f"--- LOG {name} failed: {log_err} ---", file=sys.stderr)
        raise
    finally:
        for pid in reversed(tracked_pids):
            cleanup_pid(pid)
        if started:
            run_cu(["stop", "--all"], env, check=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
