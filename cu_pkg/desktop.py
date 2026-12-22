"""Headless session lifecycle: Xvfb (with xauth) + openbox + isolated D-Bus/AT-SPI + doctor."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from .core import (
    AUTO_DISPLAY_END,
    AUTO_DISPLAY_START,
    DEFAULT_DISPLAY,
    DEFAULT_SESSION,
    DEFAULT_SIZE,
    CuError,
    alloc_lock,
    die,
    explicit_session,
    generate_session_id,
    iso_env,
    list_active_sessions,
    list_session_names,
    load_state,
    parse_display,
    parse_positive_int,
    parse_size,
    paths,
    pid_alive,
    pid_matches,
    resolve_target_session,
    save_state,
    session_health,
    signal_group,
    tail_lines,
    truncate_log_if_large,
    validate_session,
    warn,
)


def find_atspi_bin(name: str) -> str | None:
    for candidate in (f"/usr/lib/{name}", f"/usr/libexec/{name}", f"/usr/lib/at-spi2-core/{name}"):
        if Path(candidate).is_file():
            return candidate
    return shutil.which(name)


def parse_start_args(args: list[str]) -> tuple[str | None, tuple[int, int], bool, set[str]]:
    display: str | None = None
    size = DEFAULT_SIZE
    enable_a11y = True
    explicit_flags: set[str] = set()
    i = 0
    while i < len(args):
        if args[i] == "--display":
            if i + 1 >= len(args):
                die("--display requires a value")
            display = args[i + 1]
            parse_display(display)
            explicit_flags.add("display")
            i += 2
        elif args[i] == "--size":
            if i + 1 >= len(args):
                die("--size requires a value")
            size = parse_size(args[i + 1])
            explicit_flags.add("size")
            i += 2
        elif args[i] == "--a11y":
            enable_a11y = True
            explicit_flags.add("a11y")
            i += 1
        elif args[i] == "--no-a11y":
            enable_a11y = False
            explicit_flags.add("no_a11y")
            i += 1
        elif args[i] == "--allow-no-auth":
            explicit_flags.add("allow_no_auth")
            i += 1
        else:
            die(
                f"unknown option {args[i]} "
                "(usage: cu start [--size WxH] [--display :N] "
                "[--a11y|--no-a11y] [--allow-no-auth])"
            )
    if "a11y" in explicit_flags and "no_a11y" in explicit_flags:
        die("cannot combine --a11y and --no-a11y")
    return display, size, enable_a11y, explicit_flags


def _display_in_use(num: int, used_displays: set[str]) -> tuple[bool, int]:
    disp = f":{num}"
    if disp in used_displays:
        return True, 0
    lock = Path(f"/tmp/.X{num}-lock")
    sock = Path(f"/tmp/.X11-unix/X{num}")
    if lock.exists():
        try:
            raw = lock.read_text(encoding="utf-8").strip()
            lpid = int(raw)
        except Exception:
            # Unreadable or partially written lock file: treat conservatively as busy
            return True, 0
        if lpid and pid_alive(lpid):
            return True, lpid
        # Fall through to socket probe in case a live X server owns the socket without a valid lock
    if sock.exists():
        try:
            if sock.stat().st_uid != os.getuid():
                return True, 0
        except OSError:
            return True, 0
        # Probe the socket to distinguish a live non-cu X server from a stale socket file
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(0.2)
                conn.connect(str(sock))
        except (ConnectionRefusedError, FileNotFoundError):
            return False, 0
        except OSError:
            return True, 0
        return True, 0
    return False, 0


def find_free_display(
    preferred: str | None,
    session: str,
    state_root: Path,
    fallback_display: str | None = None,
) -> tuple[str, int]:
    """Select a free X display; caller must hold alloc_lock()."""
    used = {s.get("display", "") for s in list_active_sessions(state_root)}
    if preferred is not None:
        disp, num = parse_display(preferred)
        busy, lpid = _display_in_use(num, used)
        if busy:
            detail = f" (PID {lpid})" if lpid else ""
            die(f"display {disp} is already in use{detail}; pick another --display or omit it")
        return disp, num

    if fallback_display:
        try:
            fb_disp, fb_num = parse_display(fallback_display)
            busy, _ = _display_in_use(fb_num, used)
            if not busy:
                return fb_disp, fb_num
        except Exception:
            pass

    if session == DEFAULT_SESSION:
        _, def_num = parse_display(DEFAULT_DISPLAY)
        busy, _ = _display_in_use(def_num, used)
        if not busy:
            return DEFAULT_DISPLAY, def_num

    for num in range(AUTO_DISPLAY_START, AUTO_DISPLAY_END + 1):
        busy, _ = _display_in_use(num, used)
        if not busy:
            return f":{num}", num
    die(f"no free display found in :{AUTO_DISPLAY_START}-:{AUTO_DISPLAY_END}")


def _setup_xauth(display: str, xauth_file: Path) -> tuple[bool, str | None]:
    """Create a private 0600 Xauthority cookie file for Xvfb; returns (ok, error reason)."""
    xauth_bin = shutil.which("xauth")
    if not xauth_bin:
        return False, "xauth command not found"
    xauth_file.parent.mkdir(parents=True, exist_ok=True)
    xauth_file.unlink(missing_ok=True)
    fd = os.open(str(xauth_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    cookie = secrets.token_hex(16)
    env = os.environ.copy()
    env.pop("XAUTHORITY", None)
    try:
        # Pass cookie via stdin so it does not appear in /proc/<pid>/cmdline
        r = subprocess.run(
            [xauth_bin, "-f", str(xauth_file), "-q"],
            input=f"add {display} . {cookie}\n",
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        xauth_file.unlink(missing_ok=True)
        reason = str(e) or type(e).__name__
        return False, reason
    if r.returncode != 0:
        xauth_file.unlink(missing_ok=True)
        reason = r.stderr.strip() or f"xauth exited with rc={r.returncode}"
        return False, reason
    try:
        if not xauth_file.is_file() or xauth_file.stat().st_size == 0:
            xauth_file.unlink(missing_ok=True)
            return False, "xauth generated an empty cookie file"
    except OSError as e:
        xauth_file.unlink(missing_ok=True)
        return False, str(e)
    return True, None


def _cleanup_started(procs: list[subprocess.Popen], files: list[Path]):
    for proc in reversed(procs):
        if proc.poll() is None:
            signal_group(proc.pid, signal.SIGTERM)
    deadline = time.time() + 1.2
    while time.time() < deadline and any(p.poll() is None for p in procs):
        time.sleep(0.05)
    for proc in reversed(procs):
        if proc.poll() is None:
            signal_group(proc.pid, signal.SIGKILL)
        try:
            proc.wait(timeout=0.5)
        except Exception:
            pass
    for fp in files:
        try:
            if fp.is_dir():
                shutil.rmtree(fp, ignore_errors=True)
            else:
                fp.unlink(missing_ok=True)
        except OSError:
            pass


def _dbus_socket_path(runtime_dir: Path, num: int, max_len: int = 100) -> tuple[Path, Path | None]:
    """Return (socket_path, optional_fallback_dir) fitting Linux AF_UNIX SUN_LEN (108 bytes)."""
    cand = runtime_dir / f"dbus-{num}.sock"
    if len(str(cand).encode("utf-8")) <= max_len:
        return cand, None
    # Long session names or custom CU_CACHE_DIR can exceed SUN_LEN; create a private 0700 short dir
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"cu-{os.getuid()}-", dir="/tmp"))
    return tmp_dir / f"d{num}.sock", tmp_dir


def _start_isolated_a11y(
    st: dict,
    num: int,
    started: list[subprocess.Popen],
    cleanup_files: list[Path],
    atspi_log: Path,
    runtime_dir: Path,
) -> tuple[bool, str | None]:
    dbus_bin = shutil.which("dbus-daemon")
    launcher_bin = find_atspi_bin("at-spi-bus-launcher")
    registry_bin = find_atspi_bin("at-spi2-registryd")
    if not (dbus_bin and launcher_bin and registry_bin):
        missing = [
            name
            for name, val in (
                ("dbus-daemon", dbus_bin),
                ("at-spi-bus-launcher", launcher_bin),
                ("at-spi2-registryd", registry_bin),
            )
            if not val
        ]
        return False, f"missing components: {', '.join(missing)}"

    dbus_sock, dbus_sock_dir = _dbus_socket_path(runtime_dir, num)
    dbus_sock.unlink(missing_ok=True)
    dbus_addr = f"unix:path={dbus_sock}"

    local_procs: list[subprocess.Popen] = []
    local_files: list[Path] = [dbus_sock]
    if dbus_sock_dir is not None:
        local_files.append(dbus_sock_dir)
    with open(atspi_log, "ab") as alog:
        dbus_proc = subprocess.Popen(
            [dbus_bin, "--session", f"--address={dbus_addr}", "--nofork"],
            env=iso_env(st),
            stdout=alog,
            stderr=alog,
            start_new_session=True,
        )
        local_procs.append(dbus_proc)

    deadline = time.time() + 3.0
    while time.time() < deadline:
        if dbus_proc.poll() is not None:
            _cleanup_started(local_procs, local_files)
            return False, f"dbus-daemon exited early (rc={dbus_proc.returncode})"
        if dbus_sock.exists():
            break
        time.sleep(0.05)
    else:
        _cleanup_started(local_procs, local_files)
        return False, "dbus-daemon start timed out"

    started.extend(local_procs)
    cleanup_files.extend(local_files)
    st["dbus_pid"] = dbus_proc.pid
    st["dbus_addr"] = dbus_addr
    st["dbus_sock"] = str(dbus_sock)
    if dbus_sock_dir is not None:
        st["dbus_sock_dir"] = str(dbus_sock_dir)
    return True, None


def _enable_a11y_status(dbus_addr: str) -> tuple[bool, str | None]:
    """Flip org.a11y.Status.IsEnabled=true on the private bus so GTK4/GTK3 export AT-SPI trees."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        conn = Gio.DBusConnection.new_for_address_sync(
            dbus_addr,
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )
        try:
            conn.call_sync(
                "org.a11y.Bus",
                "/org/a11y/bus",
                "org.freedesktop.DBus.Properties",
                "Set",
                GLib.Variant("(ssv)", ("org.a11y.Status", "IsEnabled", GLib.Variant("b", True))),
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
            return True, None
        finally:
            try:
                conn.close_sync(None)
            except Exception:
                pass
    except Exception as e:
        return False, str(e)


def _wait_dbus_name(
    bus_addr: str,
    bus_name: str,
    proc: subprocess.Popen,
    timeout: float = 3.0,
) -> tuple[bool, str | None]:
    """Poll until a well-known D-Bus name is owned or its process exits."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except Exception:
        time.sleep(0.3)
        if proc.poll() is not None:
            return False, f"process exited early (rc={proc.returncode})"
        return True, None

    deadline = time.time() + timeout
    conn = None
    last_err = None
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                return False, f"process exited early (rc={proc.returncode})"
            try:
                if conn is None:
                    conn = Gio.DBusConnection.new_for_address_sync(
                        bus_addr,
                        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                        None,
                        None,
                    )
                res = conn.call_sync(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "NameHasOwner",
                    GLib.Variant("(s)", (bus_name,)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
                if res.unpack()[0]:
                    return True, None
            except Exception as e:
                last_err = str(e)
                if conn is not None:
                    try:
                        conn.close_sync(None)
                    except Exception:
                        pass
                    conn = None
            time.sleep(0.05)
        return False, last_err or f"timed out waiting for {bus_name} ({timeout}s)"
    finally:
        if conn is not None:
            try:
                conn.close_sync(None)
            except Exception:
                pass


def _start_atspi_daemons(
    st: dict,
    started: list[subprocess.Popen],
    atspi_log: Path,
) -> tuple[bool, str | None]:
    launcher_bin = find_atspi_bin("at-spi-bus-launcher")
    registry_bin = find_atspi_bin("at-spi2-registryd")
    if not (launcher_bin and registry_bin):
        return False, "missing at-spi-bus-launcher or at-spi2-registryd"

    env = iso_env(st)
    local_procs: list[subprocess.Popen] = []
    with open(atspi_log, "ab") as alog:
        launcher_proc = subprocess.Popen(
            [launcher_bin, "--launch-immediately"],
            env=env,
            stdout=alog,
            stderr=alog,
            start_new_session=True,
        )
        local_procs.append(launcher_proc)

    atspi_addr = None
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if launcher_proc.poll() is not None:
            _cleanup_started(local_procs, [])
            return False, f"at-spi-bus-launcher exited early (rc={launcher_proc.returncode})"
        try:
            xp = subprocess.run(
                ["xprop", "-root", "AT_SPI_BUS"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2,
            )
            m = re.search(r'"([^"]+)"', xp.stdout)
            if m:
                atspi_addr = m.group(1)
                break
        except (FileNotFoundError, subprocess.TimeoutExpired):
            _cleanup_started(local_procs, [])
            return False, "failed to read AT_SPI_BUS via xprop"
        time.sleep(0.1)

    if not atspi_addr:
        _cleanup_started(local_procs, [])
        return False, "AT_SPI_BUS address not published"

    # Launch registryd directly on the private bus to bypass host systemd activation
    reg_env = env.copy()
    reg_env["DBUS_SESSION_BUS_ADDRESS"] = atspi_addr
    reg_env["AT_SPI_BUS_ADDRESS"] = atspi_addr
    with open(atspi_log, "ab") as alog:
        reg_proc = subprocess.Popen(
            [registry_bin],
            env=reg_env,
            stdout=alog,
            stderr=alog,
            start_new_session=True,
        )
        local_procs.append(reg_proc)

    reg_ok, reg_err = _wait_dbus_name(atspi_addr, "org.a11y.atspi.Registry", reg_proc, timeout=3.0)
    if not reg_ok:
        _cleanup_started(local_procs, [])
        return False, f"at-spi2-registryd not ready: {reg_err}"

    if st.get("dbus_addr"):
        ok, err = _enable_a11y_status(st["dbus_addr"])
        if not ok:
            warn(f"could not set org.a11y.Status.IsEnabled=true (some GTK4 apps may hide a11y): {err}")

    started.extend(local_procs)
    st["atspi_launcher_pid"] = launcher_proc.pid
    st["atspi_registry_pid"] = reg_proc.pid
    st["atspi_addr"] = atspi_addr
    st["a11y"] = True
    return True, None


def _format_start_result(res: dict) -> str:
    """Render the CLI line for a start/restart result dict."""
    sess = res["session"]
    a11y_flag = res.get("a11y_state") or ("on" if res.get("a11y") else "off")
    dead = res.get("dead") or []
    dead_suffix = f" dead={','.join(dead)}" if dead else ""
    if res.get("already_running"):
        state_word = "running" if res.get("healthy") else "degraded"
        recover_suffix = (
            f"; use `cu-headless -s {sess} restart` to recover" if not res.get("healthy") else ""
        )
        return (
            f"already {state_word}: session={sess} display={res.get('display')} "
            f"geometry={res.get('width')}x{res.get('height')} a11y={a11y_flag} "
            f"auth={res.get('auth')} xvfb={res.get('xvfb_pid')} "
            f"openbox={res.get('openbox_pid')}{dead_suffix}{recover_suffix}"
        )
    if not res.get("healthy", True):
        return (
            f"[warn] degraded session={sess} display={res.get('display')} "
            f"{res.get('width')}x{res.get('height')} a11y={a11y_flag} "
            f"auth={res.get('auth')} xvfb={res.get('xvfb_pid')} "
            f"openbox={res.get('openbox_pid')}{dead_suffix}"
        )
    return (
        f"[ok] session={sess} display={res.get('display')} "
        f"{res.get('width')}x{res.get('height')} a11y={a11y_flag} "
        f"auth={res.get('auth')} xvfb={res.get('xvfb_pid')} "
        f"openbox={res.get('openbox_pid')}"
    )


def _start_session_unlocked(
    sess: str,
    preferred_display: str | None,
    size: tuple[int, int],
    enable_a11y: bool,
    explicit_flags: set[str],
    fallback_display: str | None = None,
    allow_no_auth: bool = False,
) -> dict:
    """Start a session assuming caller already holds alloc_lock(); returns structured result."""
    p = paths(sess)
    st = load_state(sess)
    if st and pid_matches(st.get("xvfb_pid", 0), "xvfb"):
        conflicts: list[str] = []
        if "display" in explicit_flags and preferred_display != st.get("display"):
            conflicts.append(f"display={preferred_display} (current {st.get('display')})")
        if "size" in explicit_flags and size != (st.get("width"), st.get("height")):
            conflicts.append(f"size={size[0]}x{size[1]} (current {st.get('width')}x{st.get('height')})")
        if "a11y" in explicit_flags and not st.get("a11y"):
            conflicts.append("a11y=on (current off)")
        if "no_a11y" in explicit_flags and st.get("a11y"):
            conflicts.append("a11y=off (current on)")
        if conflicts:
            die(
                f"session {sess!r} is already running with different settings: "
                f"{', '.join(conflicts)}; use `cu-headless -s {sess} restart` to apply new options"
            )
        h = session_health(st)
        a11y_on = bool(st.get("a11y") and h["a11y_alive"])
        a11y_state = "on" if a11y_on else ("degraded" if st.get("a11y") else "off")
        return {
            "session": sess,
            "display": st.get("display"),
            "width": st.get("width"),
            "height": st.get("height"),
            "a11y": a11y_on,
            "a11y_state": a11y_state,
            "auth": "xauth" if st.get("xauth_file") else "ac",
            "xvfb_pid": st.get("xvfb_pid"),
            "openbox_pid": st.get("openbox_pid"),
            "already_running": True,
            "healthy": h["healthy"],
            "dead": list(h["dead"]),
        }
    if st:
        # Clean up surviving daemons from a half-dead session before overwriting state.json
        _stop_session_unlocked(sess)

    display, num = find_free_display(preferred_display, sess, p.state_root, fallback_display=fallback_display)
    lock = Path(f"/tmp/.X{num}-lock")
    sock = Path(f"/tmp/.X11-unix/X{num}")
    try:
        lock.unlink(missing_ok=True)
        sock.unlink(missing_ok=True)
    except OSError as e:
        die(f"cannot remove stale X lock/socket for {display}: {e}")

    p.shots_dir.mkdir(parents=True, exist_ok=True)
    p.cache_dir.mkdir(parents=True, exist_ok=True)
    p.runtime_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(p.runtime_dir, 0o700)
    truncate_log_if_large(p.xvfb_log)
    truncate_log_if_large(p.openbox_log)
    truncate_log_if_large(p.atspi_log)

    started: list[subprocess.Popen] = []
    cleanup_files: list[Path] = [lock, sock, p.runtime_dir]
    try:
        use_xauth, xauth_err = _setup_xauth(display, p.xauth_file)
        if use_xauth:
            cleanup_files.append(p.xauth_file)
            auth_args = ["-auth", str(p.xauth_file)]
        else:
            if not allow_no_auth:
                die(
                    f"failed to initialize xauth ({xauth_err}); "
                    "install xauth or pass --allow-no-auth to run Xvfb -ac"
                )
            warn(
                f"xauth unavailable ({xauth_err}), "
                "running Xvfb with -ac because --allow-no-auth was passed"
            )
            auth_args = ["-ac"]

        with open(p.xvfb_log, "ab") as lf:
            try:
                xvfb = subprocess.Popen(
                    ["Xvfb", display, "-screen", "0", f"{size[0]}x{size[1]}x24", "-nolisten", "tcp", *auth_args],
                    stdout=lf,
                    stderr=lf,
                    start_new_session=True,
                )
                started.append(xvfb)
            except FileNotFoundError:
                die("missing command: Xvfb")

        deadline = time.time() + 8
        while time.time() < deadline:
            if xvfb.poll() is not None:
                tail = tail_lines(p.xvfb_log, 20)
                die(f"Xvfb failed to start (rc={xvfb.returncode})" + (f"\n{tail}" if tail else ""))
            if sock.exists():
                break
            time.sleep(0.1)
        else:
            tail = tail_lines(p.xvfb_log, 20)
            die("Xvfb start timed out" + (f"\n{tail}" if tail else ""))

        st = {
            "session": sess,
            "display": display,
            "xvfb_pid": xvfb.pid,
            "width": size[0],
            "height": size[1],
            "a11y": False,
            "runtime_dir": str(p.runtime_dir),
        }
        if use_xauth:
            st["xauth_file"] = str(p.xauth_file)

        dbus_ok = False
        if enable_a11y:
            dbus_ok, err = _start_isolated_a11y(st, num, started, cleanup_files, p.atspi_log, p.runtime_dir)
            if not dbus_ok:
                warn(f"isolated D-Bus unavailable, falling back to Xvfb-only mode: {err}")

        env = iso_env(st)
        with open(p.openbox_log, "ab") as ob_log:
            try:
                ob = subprocess.Popen(
                    ["openbox", "--sm-disable"],
                    env=env,
                    stdout=ob_log,
                    stderr=ob_log,
                    start_new_session=True,
                )
                started.append(ob)
            except FileNotFoundError:
                die("missing command: openbox")
        st["openbox_pid"] = ob.pid

        wm_probe_cmd = ["xprop", "-root", "_NET_CLIENT_LIST"]
        wm_deadline = time.time() + 6
        wm_done = False
        while time.time() < wm_deadline:
            if ob.poll() is not None:
                tail = tail_lines(p.openbox_log, 20)
                warn(f"openbox exited early (rc={ob.returncode})" + (f"\n{tail}" if tail else ""))
                wm_done = True
                break
            try:
                rem = max(0.5, min(3.0, wm_deadline - time.time()))
                r = subprocess.run(
                    wm_probe_cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=rem,
                )
                if r.returncode == 0 and "_NET_CLIENT_LIST(WINDOW):" in r.stdout:
                    wm_done = True
                    break
            except FileNotFoundError:
                break
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.1)
        if not wm_done:
            warn("openbox readiness probe timed out, continuing startup")

        if enable_a11y and dbus_ok:
            a11y_ok, err = _start_atspi_daemons(st, started, p.atspi_log)
            if not a11y_ok:
                warn(f"AT-SPI startup failed, falling back to Xvfb-only mode: {err}")

        save_state(st, sess)
    except BaseException:
        _cleanup_started(started, cleanup_files)
        raise

    auth_mode = "xauth" if use_xauth else "ac"
    h = session_health(st)
    a11y_on = bool(st.get("a11y") and h["a11y_alive"])
    a11y_state = "on" if a11y_on else ("degraded" if st.get("a11y") else "off")
    return {
        "session": sess,
        "display": display,
        "width": size[0],
        "height": size[1],
        "a11y": a11y_on,
        "a11y_state": a11y_state,
        "auth": auth_mode,
        "xvfb_pid": xvfb.pid,
        "openbox_pid": ob.pid,
        "already_running": False,
        "healthy": h["healthy"],
        "dead": list(h["dead"]),
    }


def start_session(
    name: str | None = None,
    *,
    display: str | None = None,
    size: tuple[int, int] = DEFAULT_SIZE,
    enable_a11y: bool = True,
    allow_no_auth: bool = False,
    explicit_flags: set[str] | None = None,
    fallback_display: str | None = None,
) -> dict:
    """Start a headless session and return a structured result; acquires alloc_lock()."""
    flags = set(explicit_flags) if explicit_flags is not None else set()
    with alloc_lock():
        if name is not None:
            sess = validate_session(name)
        else:
            sess = explicit_session() or generate_session_id()
        return _start_session_unlocked(
            sess,
            display,
            size,
            enable_a11y,
            flags,
            fallback_display=fallback_display,
            allow_no_auth=allow_no_auth,
        )


def cmd_start(args: list[str]):
    preferred_display, size, enable_a11y, explicit_flags = parse_start_args(args)
    res = start_session(
        display=preferred_display,
        size=size,
        enable_a11y=enable_a11y,
        allow_no_auth="allow_no_auth" in explicit_flags,
        explicit_flags=explicit_flags,
    )
    print(_format_start_result(res))


def _stop_session_unlocked(sess: str, purge: bool = False):
    """Stop a session and clean its files assuming caller already holds alloc_lock()."""
    st = load_state(sess)
    targets: list[tuple[int, str]] = []
    if st:
        order = (
            ("atspi_registry_pid", "at-spi2-registryd"),
            ("atspi_launcher_pid", "at-spi-bus-launcher"),
            ("openbox_pid", "openbox"),
            ("dbus_pid", "dbus-daemon"),
            ("xvfb_pid", "xvfb"),
        )
        for key, name in order:
            pid = st.get(key)
            if pid and pid_matches(pid, name):
                targets.append((pid, name))
                signal_group(pid, signal.SIGTERM)

    deadline = time.time() + 1.5
    while targets and time.time() < deadline:
        if all(not pid_matches(pid, name) for pid, name in targets):
            break
        time.sleep(0.1)

    for pid, name in targets:
        if pid_matches(pid, name):
            signal_group(pid, signal.SIGKILL)

    time.sleep(0.1)
    alive = [f"{name}:{pid}" for pid, name in targets if pid_matches(pid, name)]
    if alive:
        die(f"session {sess!r} still has running processes: {', '.join(alive)}; kept state.json")

    p = paths(sess)
    if st and st.get("display"):
        num = st["display"].lstrip(":")
        if re.fullmatch(r"\d+", num):
            for fp in (Path(f"/tmp/.X{num}-lock"), Path(f"/tmp/.X11-unix/X{num}")):
                try:
                    fp.unlink(missing_ok=True)
                except OSError:
                    pass
    for key in ("dbus_sock", "xauth_file"):
        if st and st.get(key):
            try:
                Path(st[key]).unlink(missing_ok=True)
            except OSError:
                pass
    for fp in (p.xauth_file, p.ax_cache_file, p.last_shot_file, p.state_file):
        try:
            fp.unlink(missing_ok=True)
        except OSError:
            pass
    if st and st.get("dbus_sock_dir"):
        shutil.rmtree(Path(st["dbus_sock_dir"]), ignore_errors=True)
    shutil.rmtree(p.runtime_dir, ignore_errors=True)
    if purge:
        shutil.rmtree(p.cache_dir, ignore_errors=True)
        shutil.rmtree(p.state_dir, ignore_errors=True)
    else:
        try:
            p.state_dir.rmdir()
        except OSError:
            pass


def _stop_session(sess: str, purge: bool = False):
    # Hold alloc_lock so stop cannot unlink lock/socket files reused by a concurrent start
    with alloc_lock():
        _stop_session_unlocked(sess, purge=purge)


def cmd_stop(args: list[str]):
    stop_all = False
    purge = False
    for a in args:
        if a == "--all":
            stop_all = True
        elif a == "--purge":
            purge = True
        else:
            die(f"unknown option {a} (usage: cu stop [--all] [--purge])")

    if stop_all:
        with alloc_lock():
            active_by_name = {s["session"]: s for s in list_active_sessions()}
            names = sorted(set(active_by_name.keys()) | set(list_session_names(include_cache=purge)))
            if not names:
                print("stopped (no sessions)")
                return
            failures: list[str] = []
            for name in names:
                try:
                    _stop_session_unlocked(name, purge=purge)
                except CuError as e:
                    failures.append(f"{name}: {e.msg}")
                    warn(f"failed to stop/clean session {name!r}: {e.msg}")
                    continue
                disp = active_by_name.get(name, {}).get("display")
                if disp:
                    print(f"stopped session={name} display={disp}")
                else:
                    print(f"cleaned session={name}")
            if failures:
                die(f"failed to clean {len(failures)} session(s): {'; '.join(failures)}")
        return

    sess = resolve_target_session(allow_none=True)
    if sess is None:
        print("stopped (no active sessions)")
        return
    _stop_session(sess, purge=purge)
    print(f"stopped session={sess}")


def cmd_status(args: list[str]):
    if args:
        die(f"unknown option {args[0]} (usage: cu-headless status)")
    sess = resolve_target_session(allow_none=True)
    if sess is None:
        print("status: stopped (no active sessions)")
        return
    st = load_state(sess)
    if not st:
        print(f"status: stopped (session={sess})")
        return
    h = session_health(st)
    if not h["any_alive"]:
        print(f"status: stopped (session={sess})")
        return
    state_word = "running" if h["healthy"] else "degraded"
    a11y_flag = (
        "on" if st.get("a11y") and h["a11y_alive"] else ("degraded" if st.get("a11y") else "off")
    )
    auth_mode = "xauth" if st.get("xauth_file") else "ac"
    dead_suffix = f" dead={','.join(h['dead'])}" if h["dead"] else ""
    print(
        f"status: {state_word} session={sess} display={st.get('display', '?')} "
        f"geometry={st.get('width', '?')}x{st.get('height', '?')} "
        f"a11y={a11y_flag} auth={auth_mode} xvfb={st.get('xvfb_pid')} openbox={st.get('openbox_pid')}{dead_suffix}"
    )


def cmd_sessions(args: list[str]):
    as_json = "--json" in args
    for a in args:
        if a != "--json":
            die(f"unknown option {a} (usage: cu-headless sessions [--json])")
    active = list_active_sessions()
    cur = explicit_session() or (active[0]["session"] if len(active) == 1 else None)
    if as_json:
        for s in active:
            h = session_health(s)
            s["current"] = s["session"] == cur
            s["auth"] = "xauth" if s.get("xauth_file") else "ac"
            s["healthy"] = h["healthy"]
            s["dead"] = h["dead"]
        print(json.dumps(active, ensure_ascii=False))
        return
    if not active:
        print("(no active sessions)")
        return
    for s in active:
        h = session_health(s)
        mark = "*" if s["session"] == cur else " "
        a11y_flag = (
            "on" if s.get("a11y") and h["a11y_alive"] else ("degraded" if s.get("a11y") else "off")
        )
        auth_mode = "xauth" if s.get("xauth_file") else "ac"
        dead_suffix = f" degraded(dead={','.join(h['dead'])})" if not h["healthy"] else ""
        print(
            f"{mark} session={s['session']:<16} display={s.get('display', '?'):<5} "
            f"{s.get('width', '?')}x{s.get('height', '?')} a11y={a11y_flag} auth={auth_mode} xvfb={s.get('xvfb_pid')}{dead_suffix}"
        )


def cmd_restart(args: list[str]):
    # Validate arguments before stopping the active session
    preferred_display, size, enable_a11y, explicit_flags = parse_start_args(args)
    with alloc_lock():
        sess = resolve_target_session()
        assert sess is not None
        old_st = load_state(sess)
        old_display = old_st.get("display")
        if "size" not in explicit_flags and old_st.get("width") and old_st.get("height"):
            try:
                ow, oh = int(old_st["width"]), int(old_st["height"])
                if ow > 0 and oh > 0:
                    size = (ow, oh)
            except (TypeError, ValueError):
                pass
        if "a11y" not in explicit_flags and "no_a11y" not in explicit_flags and "a11y" in old_st:
            enable_a11y = bool(old_st["a11y"])
        allow_no_auth = "allow_no_auth" in explicit_flags
        if not allow_no_auth and not shutil.which("xauth"):
            die("xauth command not found; install xauth or pass --allow-no-auth to restart with Xvfb -ac")
        _stop_session_unlocked(sess)
        res = _start_session_unlocked(
            sess,
            preferred_display,
            size,
            enable_a11y,
            explicit_flags,
            fallback_display=old_display,
            allow_no_auth=allow_no_auth,
        )
    print(_format_start_result(res))


def cmd_logs(args: list[str]):
    sess = resolve_target_session(allow_none=True) or DEFAULT_SESSION
    p = paths(sess)
    target = "app"
    lines = 40
    i = 0
    while i < len(args):
        if args[i] == "-n":
            if i + 1 >= len(args):
                die("-n requires a value")
            lines = parse_positive_int(args[i + 1], "-n")
            i += 2
        elif args[i] in ("app", "xvfb", "openbox", "atspi"):
            target = args[i]
            i += 1
        else:
            die(f"unknown option {args[i]} (usage: cu logs [app|xvfb|openbox|atspi] [-n 40])")
    log_map = {"app": p.app_log, "xvfb": p.xvfb_log, "openbox": p.openbox_log, "atspi": p.atspi_log}
    text = tail_lines(log_map[target], lines)
    print(text if text else "(no log)")


def _check_python_module(mod: str, extra: str = "") -> tuple[bool, str]:
    try:
        if mod == "gi.Atspi":
            import gi

            gi.require_version("Atspi", "2.0")
            from gi.repository import Atspi  # noqa: F401

            return True, "Atspi 2.0"
        m = __import__(mod)
        ver = getattr(m, "__version__", "")
        return True, (ver or extra or "ok")
    except Exception as e:
        return False, str(e)


def cmd_doctor(args: list[str]):
    as_json = False
    for a in args:
        if a == "--json":
            as_json = True
        else:
            die(f"unknown option {a} (usage: cu doctor [--json])")
    groups = [
        ("core", "Core headless X11", [
            ("Xvfb", shutil.which("Xvfb")),
            ("openbox", shutil.which("openbox")),
            ("xdotool", shutil.which("xdotool")),
            ("wmctrl", shutil.which("wmctrl")),
            ("xclip", shutil.which("xclip")),
            ("import", shutil.which("import")),
            ("xprop", shutil.which("xprop")),
            ("xauth", shutil.which("xauth")),
        ]),
        ("a11y", "Isolated AT-SPI bus", [
            ("dbus-daemon", shutil.which("dbus-daemon")),
            ("at-spi-bus-launcher", find_atspi_bin("at-spi-bus-launcher")),
            ("at-spi2-registryd", find_atspi_bin("at-spi2-registryd")),
        ]),
        ("host", "Read-only host inspection (optional)", [
            ("niri", shutil.which("niri")),
            ("grim", shutil.which("grim")),
        ]),
        ("extra", "Extras (optional)", [
            ("tesseract", shutil.which("tesseract")),
            ("bwrap", shutil.which("bwrap")),
        ]),
    ]
    report: dict = {"groups": {}, "python": {}, "tesseract_langs": []}
    for key, label, items in groups:
        report["groups"][key] = {
            "label": label,
            "items": {name: {"ok": bool(val), "path": val} for name, val in items},
        }
    pil_ok, pil_info = _check_python_module("PIL")
    atspi_ok, atspi_info = _check_python_module("gi.Atspi")
    report["python"] = {
        "PIL": {"ok": pil_ok, "info": pil_info},
        "gi.Atspi": {"ok": atspi_ok, "info": atspi_info},
    }
    if shutil.which("tesseract"):
        try:
            r = subprocess.run(
                ["tesseract", "--list-langs"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
            )
            if r.returncode == 0:
                report["tesseract_langs"] = [
                    line.strip()
                    for line in r.stdout.splitlines()
                    if line.strip() and not line.lower().startswith("list of")
                ]
        except Exception:
            pass

    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return

    for info in report["groups"].values():
        print(f"== {info['label']} ==")
        for name, item in info["items"].items():
            tag = "[OK]" if item["ok"] else "[MISSING]"
            print(f"  {tag:<9} {name:<22} {item['path'] or ''}")
    print("== Python packages ==")
    for name, item in report["python"].items():
        tag = "[OK]" if item["ok"] else "[MISSING]"
        print(f"  {tag:<9} {name:<22} {item['info']}")
    if report["tesseract_langs"]:
        print(f"== OCR languages ==\n  {', '.join(report['tesseract_langs'])}")
    active = list_active_sessions()
    if active:
        summary = ", ".join(f"{s['session']}={s['display']}" for s in active)
        print(f"== Active sessions ==\n  {summary}")
    else:
        print("== Active sessions ==\n  none")
