"""Core helpers: session-scoped paths, file locking, process checks, env isolation, and parsers."""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
import json
import math
import os
import pwd
import re
import secrets
import site
import subprocess
import sys
import sysconfig
import tempfile
from dataclasses import dataclass
from pathlib import Path

# Resolve real home via passwd so isolated-$HOME agent shells share session state cleanly
REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
DEFAULT_SESSION = "default"
DEFAULT_DISPLAY = ":99"
AUTO_DISPLAY_START = 100
AUTO_DISPLAY_END = 199
DEFAULT_SIZE = (1600, 1000)
MAX_LOG_BYTES = 1024 * 1024
MAX_AUTO_SHOTS = 50
DEFAULT_MAX_NODES = 2000
SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

ISO_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "TMPDIR",
        "TZ",
        "LANG",
        "LANGUAGE",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "FONTCONFIG_PATH",
        "FONTCONFIG_FILE",
        "GTK_THEME",
        "ICON_THEME",
        "QT_QPA_PLATFORMTHEME",
    }
)


PROTECTED_ISO_ENV_KEYS = frozenset({
    "DISPLAY",
    "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS",
    "AT_SPI_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "WAYLAND_SOCKET",
    "NIRI_SOCKET",
    "SWAYSOCK",
    "HYPRLAND_INSTANCE_SIGNATURE",
})

LOCKED_BACKEND_ENV_KEYS = frozenset({
    "XDG_SESSION_TYPE",
    "GDK_BACKEND",
    "QT_QPA_PLATFORM",
    "ELECTRON_OZONE_PLATFORM_HINT",
    "SDL_VIDEODRIVER",
    "MOZ_ENABLE_WAYLAND",
    "WINIT_UNIX_BACKEND",
    "CLUTTER_BACKEND",
})


class CuError(Exception):
    """Expected CLI/validation error handled uniformly by cli.py and batch."""

    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.msg = msg
        self.code = code


class CuTimeoutError(CuError):
    """Raised when a polling/wait operation exceeds its timeout."""


def die(msg: str, code: int = 1):
    raise CuError(msg, code)


def warn(msg: str):
    print(f"[warn] {msg}", file=sys.stderr)


def validate_session(name: str) -> str:
    if not name or not SESSION_RE.fullmatch(name) or name in (".", ".."):
        die(f"invalid session name: {name!r} (use 1-48 chars of A-Za-z0-9._-)")
    return name


def roots() -> tuple[Path, Path]:
    """Return (state_root, cache_root) without resolving a target session."""
    state_env = os.environ.get("CU_STATE_DIR")
    cache_env = os.environ.get("CU_CACHE_DIR")
    state_root = Path(state_env) if state_env else (REAL_HOME / ".local/state/cu-headless")
    cache_root = Path(cache_env) if cache_env else (REAL_HOME / ".cache/cu-headless")
    return state_root, cache_root


def explicit_session() -> str | None:
    raw = os.environ.get("CU_SESSION", "").strip()
    return validate_session(raw) if raw else None


def generate_session_id(state_root: Path | None = None, cache_root: Path | None = None) -> str:
    """Generate a collision-free short random session hash like `s-a3f9c1`."""
    existing = set(list_session_names(state_root=state_root, cache_root=cache_root, include_cache=True))
    for _ in range(32):
        cand = f"s-{secrets.token_hex(3)}"
        if cand not in existing:
            return cand
    return f"s-{secrets.token_hex(6)}"


def resolve_target_session(allow_none: bool = False) -> str | None:
    """Tmux-style session resolution: explicit -s/CU_SESSION, auto-attach when 1 active, error when >=2."""
    exp = explicit_session()
    if exp is not None:
        return exp
    active = list_active_sessions()
    if len(active) == 1:
        return active[0]["session"]
    if len(active) > 1:
        names = ", ".join(s["session"] for s in active)
        die(f"multiple active sessions ({names}); specify -s <name> or set CU_SESSION")
    if allow_none:
        return None
    die("no active headless sessions; run `cu-headless start` first")


def current_session() -> str:
    exp = explicit_session()
    if exp is not None:
        return exp
    return resolve_target_session(allow_none=True) or DEFAULT_SESSION


@dataclass(frozen=True)
class CuPaths:
    session: str
    state_root: Path
    cache_root: Path
    alloc_lock_file: Path
    state_dir: Path
    cache_dir: Path
    state_file: Path
    shots_dir: Path
    ax_cache_file: Path
    last_shot_file: Path
    xauth_file: Path
    runtime_dir: Path
    app_log: Path
    xvfb_log: Path
    openbox_log: Path
    atspi_log: Path


def paths(session: str | None = None) -> CuPaths:
    """Resolve session-scoped state and cache paths dynamically."""
    sess = validate_session(session) if session is not None else current_session()
    state_root, cache_root = roots()
    state_dir = state_root / "sessions" / sess
    cache_dir = cache_root / "sessions" / sess
    return CuPaths(
        session=sess,
        state_root=state_root,
        cache_root=cache_root,
        alloc_lock_file=state_root / "alloc.lock",
        state_dir=state_dir,
        cache_dir=cache_dir,
        state_file=state_dir / "state.json",
        shots_dir=cache_dir / "shots",
        ax_cache_file=cache_dir / "ax-cache.json",
        last_shot_file=cache_dir / "last-shot.png",
        xauth_file=cache_dir / "xauth",
        runtime_dir=cache_dir / "run",
        app_log=cache_dir / "app.log",
        xvfb_log=cache_dir / "xvfb.log",
        openbox_log=cache_dir / "openbox.log",
        atspi_log=cache_dir / "atspi.log",
    )


@contextlib.contextmanager
def alloc_lock():
    """Serialize display allocation and start transitions across concurrent sessions."""
    state_root, _ = roots()
    lock_file = state_root / "alloc.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def atomic_write_bytes(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str):
    atomic_write_bytes(path, text.encode("utf-8"))


def load_state(session: str | None = None) -> dict:
    sf = paths(session).state_file
    try:
        return json.loads(sf.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict, session: str | None = None):
    atomic_write_text(paths(session).state_file, json.dumps(st, ensure_ascii=False, indent=1))


def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def pid_matches(pid: int, name_sub: str) -> bool:
    """Confirm PID is alive and matches the expected executable name (guards against PID reuse)."""
    if not pid_alive(pid):
        return False
    target = name_sub.lower()
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        argv0 = raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        if argv0 and Path(argv0).name.lower() == target:
            return True
    except OSError:
        pass
    try:
        comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
        return comm == target or comm == target[:15]
    except OSError:
        return False


def signal_group(pid: int, sig: int):
    """Signal the process group only when PID is group leader to limit blast radius on PID reuse."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, sig)
            return
    except OSError:
        pass
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def list_session_names(
    state_root: Path | None = None,
    cache_root: Path | None = None,
    include_cache: bool = False,
) -> list[str]:
    """Return session directory names under state_root/sessions (and cache_root/sessions when requested)."""
    def_state, def_cache = roots()
    s_root = state_root if state_root is not None else def_state
    names: set[str] = set()
    state_sessions = s_root / "sessions"
    if state_sessions.is_dir():
        names.update(child.name for child in state_sessions.iterdir() if child.is_dir())
    if include_cache:
        c_root = cache_root if cache_root is not None else def_cache
        cache_sessions = c_root / "sessions"
        if cache_sessions.is_dir():
            names.update(child.name for child in cache_sessions.iterdir() if child.is_dir())
    return sorted(names)


def _safe_pid(val) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def session_health(st: dict) -> dict:
    """Check liveness of every expected daemon for a session state dict."""
    checks: list[tuple[str, int, str]] = [
        ("xvfb", _safe_pid(st.get("xvfb_pid")), "xvfb"),
        ("openbox", _safe_pid(st.get("openbox_pid")), "openbox"),
    ]
    if st.get("a11y"):
        checks.extend(
            [
                ("dbus", _safe_pid(st.get("dbus_pid")), "dbus-daemon"),
                ("atspi-launcher", _safe_pid(st.get("atspi_launcher_pid")), "at-spi-bus-launcher"),
                ("atspi-registry", _safe_pid(st.get("atspi_registry_pid")), "at-spi2-registryd"),
            ]
        )
    daemons = {label: pid_matches(pid, proc_name) for label, pid, proc_name in checks}
    dead = [label for label, alive in daemons.items() if not alive]
    a11y_alive = bool(
        st.get("a11y")
        and daemons.get("dbus")
        and daemons.get("atspi-launcher")
        and daemons.get("atspi-registry")
    )
    return {
        "healthy": len(dead) == 0,
        "any_alive": any(daemons.values()),
        "dead": dead,
        "daemons": daemons,
        "a11y_alive": a11y_alive,
    }


def list_active_sessions(state_root: Path | None = None) -> list[dict]:
    def_state, _ = roots()
    root = state_root if state_root is not None else def_state
    sessions_dir = root / "sessions"
    if not sessions_dir.is_dir():
        return []
    active: list[dict] = []
    for child in sorted(sessions_dir.iterdir()):
        if not child.is_dir():
            continue
        sf = child / "state.json"
        if not sf.is_file():
            continue
        try:
            st = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if st and session_health(st)["any_alive"]:
            entry = dict(st)
            entry.setdefault("session", child.name)
            active.append(entry)
    return active


def truncate_log_if_large(path: Path, max_bytes: int = MAX_LOG_BYTES):
    try:
        if path.exists() and path.stat().st_size > max_bytes:
            path.write_bytes(b"")
    except OSError:
        pass


def tail_lines(path: Path, lines: int = 40) -> str:
    if not path.exists():
        return ""
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])
    except OSError:
        return ""


def run(cmd: list[str], env: dict | None = None, timeout: float = 10, **kw) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kw,
        )
    except FileNotFoundError:
        die(f"missing command: {cmd[0]}")
    except subprocess.TimeoutExpired:
        die(f"command timed out ({timeout}s): {' '.join(cmd)}")


def iso_env(st: dict, base_env: dict[str, str] | None = None, extra_env: dict[str, str] | None = None) -> dict:
    """Build an isolated X11 + private D-Bus/AT-SPI environment with a strict host env allowlist."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k in ISO_ENV_ALLOWLIST or k.startswith("LC_")}
    if st.get("runtime_dir"):
        env["XDG_RUNTIME_DIR"] = st["runtime_dir"]
    elif st.get("session"):
        # Smoothly upgrade legacy state.json files that predate per-session runtime_dir
        try:
            rt_dir = paths(st["session"]).runtime_dir
            rt_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(rt_dir, 0o700)
            env["XDG_RUNTIME_DIR"] = str(rt_dir)
        except (OSError, CuError):
            env.pop("XDG_RUNTIME_DIR", None)
    else:
        env.pop("XDG_RUNTIME_DIR", None)
    env["DISPLAY"] = st["display"]
    env["GDK_BACKEND"] = "x11"
    env["QT_QPA_PLATFORM"] = "xcb"
    env["XDG_SESSION_TYPE"] = "x11"
    env["ELECTRON_OZONE_PLATFORM_HINT"] = "x11"
    env["SDL_VIDEODRIVER"] = "x11"
    env["MOZ_ENABLE_WAYLAND"] = "0"
    env["WINIT_UNIX_BACKEND"] = "x11"
    env["CLUTTER_BACKEND"] = "x11"
    if st.get("xauth_file"):
        env["XAUTHORITY"] = st["xauth_file"]
    if st.get("dbus_addr"):
        env["DBUS_SESSION_BUS_ADDRESS"] = st["dbus_addr"]
    if st.get("atspi_addr"):
        env["AT_SPI_BUS_ADDRESS"] = st["atspi_addr"]
        env["ACCESSIBILITY_ENABLED"] = "1"
        env["GTK_A11Y"] = "atspi"
        env["QT_ACCESSIBILITY"] = "1"
        env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
        env["NO_AT_BRIDGE"] = "0"
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                continue
            if k in PROTECTED_ISO_ENV_KEYS:
                die(f"cannot override session-isolation env var {k!r} via extra_env")
            env[k] = v
    return env


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file, rejecting protected session-isolation keys."""
    if not path.is_file():
        die(f"env file not found: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        die(f"failed to read env file {path}: {e}")
    result: dict[str, str] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[len("export") :].lstrip()
        if "=" not in line:
            die(f"invalid env line in {path}:{lineno}: {line!r}")
        key, val = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            die(f"invalid env key in {path}:{lineno}: {key!r}")
        if key in PROTECTED_ISO_ENV_KEYS:
            die(f"cannot override session-isolation env var {key!r} in {path}:{lineno}")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
    return result


def select_inherited_env(patterns: list[str], base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Select host env vars matching fnmatch patterns while never leaking protected isolation vars."""
    source = os.environ if base_env is None else base_env
    out: dict[str, str] = {}
    for pat in patterns:
        if not pat or not pat.strip():
            die("invalid empty --inherit-env pattern")
        if pat in PROTECTED_ISO_ENV_KEYS:
            die(f"cannot inherit protected session-isolation env var {pat!r}")
        for k, v in source.items():
            if k in PROTECTED_ISO_ENV_KEYS or k in LOCKED_BACKEND_ENV_KEYS:
                continue
            if fnmatch.fnmatchcase(k, pat):
                out[k] = v
    return out


def is_descendant_pid(pid: int, ancestor_pid: int, max_depth: int = 8) -> bool:
    """Return True when pid equals ancestor_pid or descends from it within max_depth hops."""
    if pid <= 0 or ancestor_pid <= 0:
        return False
    cur = pid
    visited: set[int] = set()
    for _ in range(max_depth + 1):
        if cur <= 0 or cur in visited:
            return False
        if cur == ancestor_pid:
            return True
        visited.add(cur)
        try:
            raw = Path(f"/proc/{cur}/stat").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        # comm may contain spaces and parentheses; fields after the last ')' are safe to split
        rparen = raw.rfind(")")
        if rparen < 0:
            return False
        fields = raw[rparen + 2 :].split()
        if len(fields) < 2:
            return False
        try:
            ppid = int(fields[1])
        except ValueError:
            return False
        cur = ppid
    return False


def require_state() -> dict:
    sess = resolve_target_session()
    assert sess is not None
    st = load_state(sess)
    if not st or not st.get("display") or not pid_matches(st.get("xvfb_pid", 0), "xvfb"):
        die(f"headless desktop not running for session {sess!r}; run `cu-headless -s {sess} start` first")
    return st


def parse_display(val: str) -> tuple[str, int]:
    m = re.fullmatch(r":(\d+)", val)
    if not m:
        die(f"invalid display: {val} (expected format :99)")
    return val, int(m.group(1))


def parse_size(val: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d+)x(\d+)", val.lower())
    if not m:
        die(f"invalid size: {val} (expected format 1600x1000)")
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        die(f"size must be positive integers: {val}")
    return w, h


def parse_positive_float(val: str, name: str) -> float:
    try:
        num = float(val)
    except ValueError:
        die(f"invalid {name}: {val}")
    if not math.isfinite(num) or num <= 0:
        die(f"{name} must be a finite number > 0: {val}")
    return num


def parse_positive_int(val: str, name: str) -> int:
    try:
        num = int(val)
    except ValueError:
        die(f"invalid {name}: {val}")
    if num <= 0:
        die(f"{name} must be a positive integer: {val}")
    return num


def parse_xy(sx: str, sy: str, st: dict) -> tuple[int, int]:
    try:
        fx, fy = float(sx), float(sy)
    except ValueError:
        die(f"invalid coordinates: {sx}, {sy}")
    if not (math.isfinite(fx) and math.isfinite(fy)):
        die(f"coordinates must be finite numbers: {sx}, {sy}")
    x, y = int(fx), int(fy)
    w, h = st.get("width", DEFAULT_SIZE[0]), st.get("height", DEFAULT_SIZE[1])
    if fx < 0 or fy < 0 or x < 0 or y < 0 or x >= w or y >= h:
        die(
            f"coordinates ({sx},{sy}) outside display bounds {w}x{h} "
            f"(valid: 0..{w - 1}, 0..{h - 1})"
        )
    return x, y


def installed_skill_dir() -> Path:
    """Locate the computer-use skill: source checkout, wheel data-files, then user/system prefixes."""
    candidates = [
        Path(__file__).resolve().parent.parent / "skills" / "computer-use",
        Path(sys.prefix) / "share" / "cu-headless" / "skills" / "computer-use",
    ]
    try:
        data_dir = sysconfig.get_path("data")
        if data_dir:
            candidates.append(Path(data_dir) / "share" / "cu-headless" / "skills" / "computer-use")
    except Exception:
        pass
    try:
        user_base = site.getuserbase()
        if user_base:
            candidates.append(Path(user_base) / "share" / "cu-headless" / "skills" / "computer-use")
    except Exception:
        pass
    for candidate in candidates:
        if (candidate / "SKILL.md").is_file():
            return candidate
    die("installed skill not found; reinstall cu-headless")


def wid_hex(wid: str) -> str:
    try:
        val = int(wid, 0)
    except ValueError:
        die(f"invalid window id: {wid}")
    if val < 0:
        die(f"window id cannot be negative: {wid}")
    return f"0x{val:x}"


KEY_ALIASES = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "bspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "ins": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "pagedown": "Page_Down",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
}

MOD_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "super": "super",
    "win": "super",
    "logo": "super",
    "meta": "super",
}

BUTTONS = {"left": "1", "middle": "2", "right": "3", "1": "1", "2": "2", "3": "3"}


def normalize_combo(combo: str) -> str:
    if combo == "+":
        return "+"
    if combo.endswith("++"):
        prefix = combo[:-2]
        mods = [MOD_ALIASES.get(p.lower(), p) for p in prefix.split("+") if p]
        return "+".join(mods + ["plus"])
    parts = [p for p in combo.split("+") if p]
    mods, key = [], None
    for p in parts:
        low = p.lower()
        if low in MOD_ALIASES and len(parts) > 1:
            mods.append(MOD_ALIASES[low])
        else:
            key = p
    key = key or "plus"
    norm = KEY_ALIASES.get(key.lower(), key)
    return "+".join(mods + [norm])


def _unescape_xprop_str(raw: str) -> str:
    """Unescape xprop quoted strings, including \\ooo octal UTF-8 byte sequences under non-UTF-8 locales."""
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {"n": b"\n", "t": b"\t", "r": b"\r", "\\": b"\\", '"': b'"'}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            if i + 3 < n and all("0" <= raw[i + j] <= "7" for j in (1, 2, 3)):
                val = int(raw[i + 1 : i + 4], 8)
                if val <= 255:
                    out.append(val)
                    i += 4
                    continue
                out.extend(raw[i + 1 : i + 4].encode("utf-8"))
                i += 4
                continue
            nxt = raw[i + 1]
            out.extend(escapes.get(nxt, nxt.encode("utf-8")))
            i += 2
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace")


def _extract_xprop_quoted(text: str) -> list[str]:
    return [_unescape_xprop_str(m.group(1)) for m in re.finditer(r'"((?:\\.|[^"\\])*)"', text)]


def parse_xprop_root(stdout: str) -> tuple[list[int], int | None]:
    """Parse `xprop -root _NET_CLIENT_LIST _NET_ACTIVE_WINDOW` output."""
    client_ids: list[int] = []
    active_dec: int | None = None
    for line in stdout.splitlines():
        if line.startswith("_NET_CLIENT_LIST"):
            if "#" in line:
                tail = line.split("#", 1)[1]
                for tok in re.findall(r"0x[0-9a-fA-F]+", tail):
                    wid = int(tok, 16)
                    if wid > 0:
                        client_ids.append(wid)
        elif line.startswith("_NET_ACTIVE_WINDOW"):
            if "#" in line:
                m = re.search(r"0x[0-9a-fA-F]+", line.split("#", 1)[1])
                if m:
                    val = int(m.group(0), 16)
                    active_dec = val if val > 0 else None
    return client_ids, active_dec


def parse_xprop_window(wid_dec: int, xprop_out: str, geom_out: str, active_dec: int | None = None) -> dict:
    """Build a structured window dict from `xprop -id` and `xdotool getwindowgeometry --shell`."""
    pid = 0
    wm_class = ""
    net_name: str | None = None
    fallback_name = ""

    for line in xprop_out.splitlines():
        if line.startswith("_NET_WM_PID") and "=" in line:
            m = re.search(r"\d+", line.split("=", 1)[1])
            if m:
                pid = int(m.group(0))
        elif line.startswith("WM_CLASS") and "=" in line:
            vals = _extract_xprop_quoted(line.split("=", 1)[1])
            if vals:
                wm_class = ".".join(vals)
        elif line.startswith("_NET_WM_NAME") and "=" in line:
            vals = _extract_xprop_quoted(line.split("=", 1)[1])
            if vals:
                net_name = vals[0]
        elif line.startswith("WM_NAME") and "=" in line:
            vals = _extract_xprop_quoted(line.split("=", 1)[1])
            if vals:
                fallback_name = vals[0]

    geom: dict[str, int] = {}
    for line in geom_out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().upper()
            try:
                geom[k] = int(v.strip())
            except ValueError:
                pass

    # xdotool getwindowgeometry already returns client-area screen origin (matches AT-SPI and `import -window`)
    x = geom.get("X", 0)
    y = geom.get("Y", 0)
    w = geom.get("WIDTH", 0)
    h = geom.get("HEIGHT", 0)
    title = (net_name if net_name is not None else fallback_name).strip()
    return {
        "id": wid_dec,
        "hex": f"0x{wid_dec:08x}",
        "pid": pid,
        "x": x,
        "y": y,
        "width": w,
        "height": h,
        "class": wm_class,
        "title": title,
        "active": active_dec == wid_dec,
    }


def list_windows(st: dict) -> tuple[list[dict], int | None]:
    env = iso_env(st)
    r_root = run(["xprop", "-root", "_NET_CLIENT_LIST", "_NET_ACTIVE_WINDOW"], env=env)
    if r_root.returncode != 0:
        die(f"xprop failed: {r_root.stderr.strip()}")
    client_ids, active_dec = parse_xprop_root(r_root.stdout)
    rows: list[dict] = []
    for wid_dec in client_ids:
        hx = f"0x{wid_dec:08x}"
        rx = run(
            [
                "xprop",
                "-id",
                hx,
                "-f",
                "_NET_WM_NAME",
                "8u",
                "-f",
                "WM_NAME",
                "8s",
                "-f",
                "WM_CLASS",
                "8s",
                "_NET_WM_PID",
                "WM_CLASS",
                "_NET_WM_NAME",
                "WM_NAME",
            ],
            env=env,
            timeout=5,
        )
        if rx.returncode != 0:
            continue
        rg = run(["xdotool", "getwindowgeometry", "--shell", str(wid_dec)], env=env, timeout=5)
        if rg.returncode != 0:
            continue
        rows.append(parse_xprop_window(wid_dec, rx.stdout, rg.stdout, active_dec=active_dec))
    for row in rows:
        annotate_window_clipping(
            row,
            int(st.get("width", DEFAULT_SIZE[0])),
            int(st.get("height", DEFAULT_SIZE[1])),
        )
    return rows, active_dec


def annotate_window_clipping(w: dict, display_w: int, display_h: int) -> dict:
    """Annotate a window dict with its on-screen intersection rect and whether it is clipped."""
    x, y = w["x"], w["y"]
    width, height = w["width"], w["height"]
    vx1 = max(0, x)
    vy1 = max(0, y)
    vx2 = min(display_w, x + width)
    vy2 = min(display_h, y + height)
    vw = max(0, vx2 - vx1)
    vh = max(0, vy2 - vy1)
    w["visible_rect"] = [vx1, vy1, vw, vh]
    w["clipped"] = bool(width > 0 and height > 0 and (vw < width or vh < height))
    return w


def format_window_row(w: dict) -> str:
    mark = "*" if w.get("active") else " "
    row = (
        f"{mark} id={w['id']:<8} pid={w['pid']:<7} "
        f"{w['width']}x{w['height']}+{w['x']}+{w['y']} "
        f"class={w['class']} title={w['title'][:60]}"
    )
    if w.get("clipped"):
        row += " [clipped]"
    return row
