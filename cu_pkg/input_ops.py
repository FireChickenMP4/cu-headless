"""App launch, window management, clipboard, input actions, batching, and host window listing."""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import a11y, vision
from .core import (
    BUTTONS,
    CuError,
    CuTimeoutError,
    die,
    format_window_row,
    is_descendant_pid,
    iso_env,
    list_windows,
    normalize_combo,
    parse_env_file,
    parse_positive_float,
    parse_positive_int,
    parse_xy,
    select_inherited_env,
    paths,
    require_state,
    run,
    tail_lines,
    truncate_log_if_large,
    warn,
    wid_hex,
)


def cmd_ls(args: list[str]):
    as_json = False
    for a in args:
        if a == "--json":
            as_json = True
        else:
            die(f"unknown option {a} (usage: cu ls [--json])")
    st = require_state()
    rows, _ = list_windows(st)
    if as_json:
        print(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        print("(no windows)")
        return
    for w in rows:
        print(format_window_row(w))


def _resolve_audio_env(mode: str) -> dict[str, str]:
    """Map an --audio mode to env overrides for the isolated session."""
    if mode == "null":
        return {"SDL_AUDIODRIVER": "dummy", "PULSE_SERVER": "none"}
    if mode == "host":
        server = os.environ.get("PULSE_SERVER")
        if not server:
            sock = Path(f"/run/user/{os.getuid()}/pulse/native")
            if sock.exists():
                server = f"unix:{sock}"
            else:
                die("host PulseAudio/PipeWire socket not found; pass --env PULSE_SERVER=... explicitly")
        return {"PULSE_SERVER": server}
    die(f"invalid --audio mode: {mode!r} (use host|null)")


def launch_app(
    cmd_args: list[str],
    *,
    wait_win: bool = False,
    timeout: float = 10.0,
    cwd: str | None = None,
    use_shell: bool = False,
    extra_env: dict[str, str] | None = None,
    audio: str | None = None,
) -> dict:
    """Launch a detached command in the isolated session and optionally wait for its window."""
    if not cmd_args:
        die("launch requires a non-empty command")
    if cwd is None:
        cwd = os.getcwd()
    if not Path(cwd).is_dir():
        die(f"working directory does not exist or is not a directory: {cwd}")
    if extra_env:
        for k in extra_env:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                die(f"invalid env var name: {k!r}")
    # --audio sits below explicit extra_env so callers can override the server
    effective_env: dict[str, str] = _resolve_audio_env(audio) if audio is not None else {}
    if extra_env:
        effective_env.update(extra_env)
    extra_env = effective_env or None
    st = require_state()
    before_ids = set()
    if wait_win:
        before_rows, _ = list_windows(st)
        before_ids = {w["id"] for w in before_rows}

    app_log = paths().app_log
    app_log.parent.mkdir(parents=True, exist_ok=True)
    truncate_log_if_large(app_log)
    if use_shell:
        # Single-token commands keep their own quoting; multi-token args are quoted
        shell_cmd = cmd_args[0] if len(cmd_args) == 1 else shlex.join(cmd_args)
        popen_cmd = ["/bin/sh", "-c", shell_cmd]
    else:
        popen_cmd = cmd_args
    with open(app_log, "ab") as lf:
        try:
            proc = subprocess.Popen(
                popen_cmd,
                env=iso_env(st, extra_env=extra_env),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=lf,
                stderr=lf,
                start_new_session=True,
            )
        except FileNotFoundError:
            die(f"command not found: {popen_cmd[0]}")

    time.sleep(0.35)
    rc = proc.poll()
    if rc is not None and rc != 0:
        tail = tail_lines(app_log, 20)
        die(f"app exited immediately (rc={rc})" + (f"\n{tail}" if tail else ""))

    desc = " ".join(cmd_args)
    if not wait_win:
        return {"pid": proc.pid, "cmd": desc, "window": None}

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows, _ = list_windows(st)
        new_own = [
            w for w in rows
            if w["id"] not in before_ids and (w["pid"] == proc.pid or is_descendant_pid(w["pid"], proc.pid))
        ]
        hit = new_own[0] if new_own else None
        if hit:
            return {"pid": proc.pid, "cmd": desc, "window": hit}
        if proc.poll() is not None and proc.returncode != 0:
            tail = tail_lines(app_log, 20)
            die(f"app exited before window appeared (rc={proc.returncode})" + (f"\n{tail}" if tail else ""))
        time.sleep(0.2)
    rc = proc.poll()
    state_note = f"pid={proc.pid}, still running" if rc is None else f"pid={proc.pid}, exited rc={rc}"
    tail = tail_lines(app_log, 20)
    die(f"timed out waiting for new window ({timeout}s, {state_note}): {desc}" + (f"\n{tail}" if tail else ""))


def merge_launch_env(
    *,
    inherit_patterns: list[str] | None = None,
    env_files: list[Path] | None = None,
    audio_mode: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str] | None:
    """Merge launch env sources from lowest to highest: inherited < env files < audio < extra."""
    merged_env: dict[str, str] = {}
    if inherit_patterns:
        merged_env.update(select_inherited_env(inherit_patterns))
    for fp in env_files or []:
        merged_env.update(parse_env_file(Path(fp)))
    if audio_mode is not None:
        merged_env.update(_resolve_audio_env(audio_mode))
    if extra_env:
        merged_env.update(extra_env)
    return merged_env or None


def cmd_launch(args: list[str]):
    wait_win = False
    timeout = 10.0
    cwd = os.getcwd()
    use_shell = False
    extra_env: dict[str, str] = {}
    inherit_patterns: list[str] = []
    env_files: list[Path] = []
    audio_mode: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a == "--wait":
            wait_win = True
            i += 1
        elif a == "--shell":
            use_shell = True
            i += 1
        elif a == "--timeout":
            if i + 1 >= len(args):
                die("--timeout requires a value")
            timeout = parse_positive_float(args[i + 1], "--timeout")
            i += 2
        elif a == "--cwd":
            if i + 1 >= len(args):
                die("--cwd requires a value")
            cwd = args[i + 1]
            i += 2
        elif a == "--env":
            if i + 1 >= len(args):
                die("--env requires a value")
            val = args[i + 1]
            parts = val.split("=", 1)
            if len(parts) != 2 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", parts[0]):
                die(f"invalid --env value {val!r} (expected KEY=VALUE)")
            extra_env[parts[0]] = parts[1]
            i += 2
        elif a == "--env-file":
            if i + 1 >= len(args):
                die("--env-file requires a value")
            env_files.append(Path(args[i + 1]))
            i += 2
        elif a == "--inherit-env":
            if i + 1 >= len(args):
                die("--inherit-env requires a value")
            inherit_patterns.append(args[i + 1])
            i += 2
        elif a == "--audio":
            if i + 1 >= len(args):
                die("--audio requires a value")
            audio_mode = args[i + 1]
            i += 2
        elif a.startswith("--audio="):
            audio_mode = a.split("=", 1)[1]
            i += 1
        else:
            break
    cmd_args = args[i:]
    if not cmd_args:
        die(
            "usage: cu launch [--wait] [--timeout S] [--cwd DIR] [--env KEY=VAL] "
            "[--env-file PATH] [--inherit-env PAT] [--audio host|null] [--shell] [--] <command...>"
        )
    if not Path(cwd).is_dir():
        die(f"working directory does not exist or is not a directory: {cwd}")

    merged_env = merge_launch_env(
        inherit_patterns=inherit_patterns,
        env_files=env_files,
        audio_mode=audio_mode,
        extra_env=extra_env,
    )

    res = launch_app(
        cmd_args,
        wait_win=wait_win,
        timeout=timeout,
        cwd=cwd,
        use_shell=use_shell,
        extra_env=merged_env,
    )
    print(f"launched pid={res['pid']}: {res['cmd']}")
    hit = res["window"]
    if hit:
        print(format_window_row(hit))


def cmd_wait(args: list[str]):
    st = require_state()
    pattern = None
    ax_pattern = None
    app_pattern = None
    interactive_only = False
    target_pid = None
    timeout = 10.0
    interval = 0.25
    stable = False
    pixel_change = False
    crop: str | None = None
    as_json = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--window":
            if i + 1 >= len(args):
                die("--window requires a value")
            pattern = args[i + 1]
            i += 2
        elif a == "--ax":
            if i + 1 >= len(args):
                die("--ax requires a value")
            ax_pattern = args[i + 1]
            i += 2
        elif a == "--app":
            if i + 1 >= len(args):
                die("--app requires a value")
            app_pattern = args[i + 1]
            i += 2
        elif a == "--interactive":
            interactive_only = True
            i += 1
        elif a == "--pid":
            if i + 1 >= len(args):
                die("--pid requires a value")
            target_pid = parse_positive_int(args[i + 1], "--pid")
            i += 2
        elif a == "--timeout":
            if i + 1 >= len(args):
                die("--timeout requires a value")
            timeout = parse_positive_float(args[i + 1], "--timeout")
            i += 2
        elif a == "--interval":
            if i + 1 >= len(args):
                die("--interval requires a value")
            interval = parse_positive_float(args[i + 1], "--interval")
            i += 2
        elif a == "--stable":
            stable = True
            i += 1
        elif a == "--pixel-change":
            pixel_change = True
            i += 1
        elif a == "--crop":
            if i + 1 >= len(args):
                die("--crop requires a value")
            crop = args[i + 1]
            i += 2
        elif a == "--json":
            as_json = True
            i += 1
        else:
            die(f"unknown option {a}")

    if pixel_change and (stable or ax_pattern is not None or pattern is not None or target_pid is not None):
        die("--pixel-change cannot be combined with --stable, --ax, --window, or --pid")
    if stable and (ax_pattern is not None or pattern is not None or target_pid is not None):
        die("--stable cannot be combined with --ax, --window, or --pid")
    if ax_pattern is not None and target_pid is not None:
        die("--ax cannot be combined with --pid")
    if ax_pattern is None and (app_pattern is not None or interactive_only):
        die("--app and --interactive can only be used with --ax")
    if crop is not None and not (stable or pixel_change):
        die("--crop can only be used with --stable or --pixel-change")

    if stable:
        elapsed = vision.wait_screen_stable(st, timeout=timeout, interval=interval, crop=crop)
        if as_json:
            print(json.dumps({"stable": True, "elapsed": round(elapsed, 3)}))
        else:
            print(f"stable in {elapsed:.2f}s")
        return

    if pixel_change:
        elapsed = vision.wait_pixel_change(st, timeout=timeout, interval=interval, crop=crop)
        if as_json:
            print(json.dumps({"changed": True, "elapsed": round(elapsed, 3)}))
        else:
            print(f"changed in {elapsed:.2f}s")
        return

    if ax_pattern is not None:
        hits = a11y.wait_ax(
            st,
            ax_pattern,
            app_pattern=app_pattern,
            window_pattern=pattern,
            interactive_only=interactive_only,
            timeout=timeout,
            interval=interval,
        )
        if as_json:
            print(json.dumps({"matched": True, "count": len(hits), "matches": hits}, ensure_ascii=False))
        else:
            print(f"matched {len(hits)} node(s):")
            for item in hits[:10]:
                print(" ", a11y._format_flat_node("=", item))
        return

    w = wait_window(pattern=pattern, target_pid=target_pid, timeout=timeout, interval=interval)
    if as_json:
        print(json.dumps(w, ensure_ascii=False))
    else:
        print(format_window_row(w))


def wait_window(
    *,
    pattern: str | None = None,
    target_pid: int | None = None,
    timeout: float = 10.0,
    interval: float = 0.25,
) -> dict:
    """Poll session windows until one matches the title/class regex and optional PID."""
    st = require_state()
    regex = None
    if pattern is not None:
        try:
            regex = re.compile(pattern, re.IGNORECASE)
        except re.error as e:
            die(f"invalid regex {pattern!r}: {e}")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows, _ = list_windows(st)
        for w in rows:
            if target_pid is not None and w["pid"] != target_pid:
                continue
            if regex is not None and not (regex.search(w["title"]) or regex.search(w["class"])):
                continue
            return w
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(interval, rem))
    raise CuTimeoutError(f"timed out waiting for window ({timeout}s)")


def clip_set(st: dict, text: str):
    """Write text to the isolated clipboard (omit -loops 1 to avoid TARGETS negotiation drops)."""
    env = iso_env(st)
    try:
        p = subprocess.Popen(
            ["xclip", "-selection", "clipboard", "-i"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            p.communicate(input=text.encode("utf-8"), timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=1)
            die("clipboard write timed out")
        except (BrokenPipeError, OSError) as e:
            die(f"clipboard write failed: {e}")
        if p.returncode != 0:
            die(f"clipboard write failed (xclip rc={p.returncode})")
    except FileNotFoundError:
        die("missing command: xclip")


def clip_get(st: dict) -> str:
    r = run(["xclip", "-selection", "clipboard", "-o"], env=iso_env(st), timeout=5)
    if r.returncode != 0:
        err = r.stderr.strip().lower()
        if not err or "not available" in err or "target" in err:
            return ""
        die(f"clipboard read failed: {r.stderr.strip()}")
    return r.stdout


def cmd_clip(args: list[str]):
    st = require_state()
    if not args or args[0] == "get":
        sys.stdout.write(clip_get(st))
        return
    if args[0] == "set":
        rest = args[1:]
        if not rest:
            die("usage: cu clip set <text...>  (or `cu clip set -` to read stdin)")
        text = sys.stdin.read() if rest == ["-"] else " ".join(rest)
        clip_set(st, text)
        print(f"clipboard set ({len(text)} chars)")
        return
    die("usage: cu clip [get | set <text...> | set -]")


def cmd_type(args: list[str]):
    st = require_state()
    force_paste = False
    no_paste = False
    paste_key = "ctrl+v"
    press_enter = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a == "--paste":
            force_paste = True
            i += 1
        elif a == "--no-paste":
            no_paste = True
            i += 1
        elif a == "--paste-key":
            if i + 1 >= len(args):
                die("--paste-key requires a value")
            paste_key = normalize_combo(args[i + 1])
            i += 2
        elif a == "--enter":
            press_enter = True
            i += 1
        else:
            break
    rest = args[i:]
    if not rest:
        die("usage: cu type [--paste|--no-paste] [--paste-key COMBO] [--enter] <text...> | -")
    text = sys.stdin.read() if rest == ["-"] else " ".join(rest)
    env = iso_env(st)

    use_paste = force_paste or (not no_paste and (not text.isascii() or "\n" in text or len(text) > 200))
    if use_paste:
        clip_set(st, text)
        time.sleep(0.15)
        r = run(["xdotool", "key", "--clearmodifiers", paste_key], env=env, timeout=10)
        if r.returncode != 0:
            die(f"xdotool key failed: {r.stderr.strip()}")
    else:
        r = run(["xdotool", "type", "--clearmodifiers", "--delay", "8", "--", text], env=env, timeout=30)
        if r.returncode != 0:
            die(f"xdotool type failed: {r.stderr.strip()}")

    if press_enter:
        time.sleep(0.05)
        r = run(["xdotool", "key", "--clearmodifiers", "Return"], env=env, timeout=10)
        if r.returncode != 0:
            die(f"xdotool key Return failed: {r.stderr.strip()}")
    mode = "paste" if use_paste else "type"
    print(f"typed {len(text)} chars ({mode})" + (" +Enter" if press_enter else ""))


def cmd_key(args: list[str]):
    st = require_state()
    if not args:
        die("usage: cu key <combo>...  e.g. cu key ctrl+c Return alt+Tab")
    combos = [normalize_combo(c) for c in args]
    r = run(["xdotool", "key", "--clearmodifiers", *combos], env=iso_env(st), timeout=15)
    if r.returncode != 0:
        die(f"xdotool key failed: {r.stderr.strip()}")
    print(f"keys: {' '.join(combos)}")


def _parse_target_args(
    args: list[str],
    *,
    allow_flags: dict[str, str] | None = None,
    positional_kind: str = "coordinates",
) -> tuple[dict, list[str]]:
    """Parse --ref/--text/--nth plus optional extra flags, returning (options, positionals).

    `allow_flags` maps extra option names to "bool" or "value"; parsed values land
    in the options dict under the flag stem with dashes replaced by underscores.
    """
    allow = allow_flags or {}
    opts: dict = {"ref": None, "text": None, "nth": None}
    for flag, kind in allow.items():
        opts[flag.lstrip("-").replace("-", "_")] = False if kind == "bool" else None
    pos: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--ref":
            if i + 1 >= len(args):
                die("--ref requires a value")
            opts["ref"] = parse_positive_int(args[i + 1], "--ref")
            i += 2
        elif a == "--text":
            if i + 1 >= len(args):
                die("--text requires a value")
            opts["text"] = args[i + 1]
            i += 2
        elif a == "--nth":
            if i + 1 >= len(args):
                die("--nth requires a value")
            opts["nth"] = parse_positive_int(args[i + 1], "--nth")
            i += 2
        elif a in allow:
            key = a.lstrip("-").replace("-", "_")
            if allow[a] == "bool":
                opts[key] = True
                i += 1
            else:
                if i + 1 >= len(args):
                    die(f"{a} requires a value")
                opts[key] = args[i + 1]
                i += 2
        elif a.startswith("--"):
            die(f"unknown option {a}")
        else:
            pos.append(a)
            i += 1

    if opts["ref"] is not None and opts["text"] is not None:
        die("--ref and --text cannot be combined")
    if opts["nth"] is not None and opts["text"] is None:
        die("--nth can only be used with --text")
    if (opts["ref"] is not None or opts["text"] is not None) and pos:
        die(f"--ref/--text cannot be combined with {positional_kind}")
    return opts, pos


def cmd_move(args: list[str]):
    st = require_state()
    opts, pos = _parse_target_args(args)
    ref_id, text_query, nth = opts["ref"], opts["text"], opts["nth"]
    if ref_id is not None or text_query is not None:
        entry = a11y.resolve_ref(st, ref_id=ref_id, text_query=text_query, nth=nth)
        if not entry.get("bbox_valid") or not entry.get("center"):
            die(f"ref={entry['ref']} has no global screen coords (relative toolkit); use `cu shot --grid`")
        x, y = entry["center"]
    else:
        if len(pos) != 2:
            die("usage: cu move <x> <y> | --ref <N> | --text <STR> [--nth N]")
        x, y = parse_xy(pos[0], pos[1], st)
    r = run(["xdotool", "mousemove", str(x), str(y)], env=iso_env(st))
    if r.returncode != 0:
        die(f"xdotool failed: {r.stderr.strip()}")
    print(f"moved {x},{y}")


def cmd_click(args: list[str]):
    st = require_state()
    opts, pos = _parse_target_args(
        args,
        allow_flags={"--button": "value", "--count": "value", "--double": "bool"},
    )
    ref_id, text_query, nth = opts["ref"], opts["text"], opts["nth"]
    button = "1"
    if opts["button"] is not None:
        val = opts["button"].lower()
        if val not in BUTTONS:
            die(f"invalid button: {opts['button']} (use left|middle|right|1|2|3)")
        button = BUTTONS[val]
    if opts["double"] and opts["count"] is not None:
        die("--double and --count cannot be combined")
    count = 2 if opts["double"] else (parse_positive_int(opts["count"], "--count") if opts["count"] is not None else 1)

    env = iso_env(st)
    if ref_id is not None or text_query is not None:
        entry = a11y.resolve_ref(st, ref_id=ref_id, text_query=text_query, nth=nth)
        if entry.get("bbox_valid") and entry.get("center"):
            cx, cy = entry["center"]
            r = run(["xdotool", "mousemove", str(cx), str(cy)], env=env)
            if r.returncode != 0:
                die(f"xdotool mousemove failed: {r.stderr.strip()}")
            time.sleep(0.05)
            r = run(["xdotool", "click", "--repeat", str(count), "--delay", "80", button], env=env)
            if r.returncode != 0:
                die(f"xdotool click failed: {r.stderr.strip()}")
            print(f"clicked ref={entry['ref']} button={button} x{count} at {cx},{cy} ({entry.get('name')!r})")
            return
        # Toolkits like GTK4 on X11 expose only relative coords; fall back to AT-SPI action for left click
        if button == "1" and count == 1 and entry.get("actions"):
            done = a11y.do_ax_action(st, entry)
            print(f"clicked via at-spi ref={entry['ref']} action={done} ({entry.get('name')!r})")
            return
        die(
            f"ref={entry['ref']} has no global screen coords and no AT-SPI primary action; "
            "use `cu shot --grid` or `cu act <ref>`"
        )

    coords = None
    if len(pos) == 2:
        coords = parse_xy(pos[0], pos[1], st)
        r = run(["xdotool", "mousemove", str(coords[0]), str(coords[1])], env=env)
        if r.returncode != 0:
            die(f"xdotool mousemove failed: {r.stderr.strip()}")
        time.sleep(0.05)
    elif pos:
        die("usage: cu click [x y | --ref N | --text STR [--nth N]] [--button left|right|middle] [--count N | --double]")
    r = run(["xdotool", "click", "--repeat", str(count), "--delay", "80", button], env=env)
    if r.returncode != 0:
        die(f"xdotool click failed: {r.stderr.strip()}")
    print(f"clicked button={button} x{count}" + (f" at {coords[0]},{coords[1]}" if coords else ""))


def cmd_drag(args: list[str]):
    st = require_state()
    button = "1"
    steps = 10
    pos = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--button":
            if i + 1 >= len(args):
                die("--button requires a value")
            val = args[i + 1].lower()
            if val not in BUTTONS:
                die(f"invalid button: {args[i + 1]} (use left|middle|right|1|2|3)")
            button = BUTTONS[val]
            i += 2
        elif a == "--steps":
            if i + 1 >= len(args):
                die("--steps requires a value")
            steps = parse_positive_int(args[i + 1], "--steps")
            i += 2
        elif a.startswith("--"):
            die(f"unknown option {a}")
        else:
            pos.append(a)
            i += 1
    if len(pos) != 4:
        die("usage: cu drag <x1> <y1> <x2> <y2> [--button left|right|middle] [--steps N]")
    x1, y1 = parse_xy(pos[0], pos[1], st)
    x2, y2 = parse_xy(pos[2], pos[3], st)
    env = iso_env(st)

    r = run(["xdotool", "mousemove", str(x1), str(y1)], env=env)
    if r.returncode != 0:
        die(f"xdotool mousemove failed: {r.stderr.strip()}")
    time.sleep(0.05)
    r = run(["xdotool", "mousedown", button], env=env)
    if r.returncode != 0:
        die(f"xdotool mousedown failed: {r.stderr.strip()}")
    try:
        for s in range(1, steps + 1):
            nx = round(x1 + (x2 - x1) * s / steps)
            ny = round(y1 + (y2 - y1) * s / steps)
            rm = run(["xdotool", "mousemove", str(nx), str(ny)], env=env)
            if rm.returncode != 0:
                die(f"xdotool mousemove failed: {rm.stderr.strip()}")
            time.sleep(0.02)
    finally:
        run(["xdotool", "mouseup", button], env=env)
    print(f"dragged button={button} ({x1},{y1}) -> ({x2},{y2}) steps={steps}")


def cmd_scroll(args: list[str]):
    st = require_state()
    at_spec = None
    vals = []
    i = 0
    while i < len(args):
        if args[i] == "--at":
            if i + 1 >= len(args):
                die("--at requires a value")
            at_spec = args[i + 1]
            i += 2
        else:
            vals.append(args[i])
            i += 1
    if not vals:
        die("usage: cu scroll <dy> [dx] [--at x,y]  (dy>0 scrolls down)")
    try:
        dy = float(vals[0])
        dx = float(vals[1]) if len(vals) > 1 else 0.0
    except ValueError:
        die(f"invalid scroll values: {' '.join(vals)}")
    if not (math.isfinite(dy) and math.isfinite(dx)):
        die(f"scroll values must be finite numbers: {' '.join(vals)}")

    env = iso_env(st)
    if at_spec:
        parts = [p.strip() for p in at_spec.split(",")]
        if len(parts) != 2:
            die(f"invalid --at coordinates: {at_spec} (expected x,y)")
        ax, ay = parse_xy(parts[0], parts[1], st)
        r = run(["xdotool", "mousemove", str(ax), str(ay)], env=env)
        if r.returncode != 0:
            die(f"xdotool mousemove failed: {r.stderr.strip()}")
        time.sleep(0.05)

    if dx:
        btn = 7 if dx > 0 else 6
        r = run(["xdotool", "click", "--repeat", str(max(1, int(abs(dx) + 0.5))), "--delay", "40", str(btn)], env=env)
        if r.returncode != 0:
            die(f"xdotool failed: {r.stderr.strip()}")
    if dy:
        btn = 5 if dy > 0 else 4
        r = run(["xdotool", "click", "--repeat", str(max(1, int(abs(dy) + 0.5))), "--delay", "40", str(btn)], env=env)
        if r.returncode != 0:
            die(f"xdotool failed: {r.stderr.strip()}")
    print(f"scrolled dy={dy} dx={dx}" + (f" at {at_spec}" if at_spec else ""))


def cmd_focus(args: list[str]):
    st = require_state()
    opts, pos = _parse_target_args(args, positional_kind="window id")
    ref_id, text_query, nth = opts["ref"], opts["text"], opts["nth"]
    if ref_id is not None or text_query is not None:
        entry = a11y.resolve_ref(st, ref_id=ref_id, text_query=text_query, nth=nth)
        try:
            a11y.do_ax_action(st, entry, action_name="focus")
            print(f"focused ref={entry['ref']} ({entry.get('name')!r})")
            return
        except CuError:
            if entry.get("bbox_valid") and entry.get("center"):
                cx, cy = entry["center"]
                rm = run(["xdotool", "mousemove", str(cx), str(cy)], env=iso_env(st))
                if rm.returncode != 0:
                    die(f"xdotool mousemove failed: {rm.stderr.strip()}")
                time.sleep(0.05)
                rc = run(["xdotool", "click", "1"], env=iso_env(st))
                if rc.returncode != 0:
                    die(f"xdotool click failed: {rc.stderr.strip()}")
                print(f"focused ref={entry['ref']} via click at {cx},{cy}")
                return
            raise
    if len(pos) != 1:
        die("usage: cu focus <window-id> | --ref <N> | --text <STR> [--nth N]")
    r = run(["wmctrl", "-i", "-a", wid_hex(pos[0])], env=iso_env(st))
    if r.returncode != 0:
        die(f"wmctrl failed: {r.stderr.strip()}")
    print(f"focused {pos[0]}")


def cmd_close(args: list[str]):
    st = require_state()
    if len(args) != 1:
        die("usage: cu close <window-id>")
    r = run(["wmctrl", "-i", "-c", wid_hex(args[0])], env=iso_env(st))
    if r.returncode != 0:
        die(f"wmctrl failed: {r.stderr.strip()}")
    print(f"closed {args[0]}")


def cmd_movewin(args: list[str]):
    st = require_state()
    if len(args) == 2 and args[1] == "--fit":
        wid = args[0]
        hex_id = wid_hex(wid)
        env = iso_env(st)
        # Unmaximize first (best-effort) so the geometry request applies to a restored window
        run(["wmctrl", "-i", "-r", hex_id, "-b", "remove,maximized_vert,maximized_horz"], env=env)
        w, h = st["width"], st["height"]
        r = run(["wmctrl", "-i", "-r", hex_id, "-e", f"0,0,0,{w},{h}"], env=env)
        if r.returncode != 0:
            die(f"wmctrl failed: {r.stderr.strip()}")
        # Some apps ignore programmatic resize; report the geometry the WM actually kept
        time.sleep(0.1)
        target_dec = int(hex_id, 16)
        try:
            rows, _ = list_windows(st)
        except CuError:
            rows = []
        rw = next((row for row in rows if row["id"] == target_dec), None)
        if rw is None:
            print(f"fitted {wid} -> 0,0 {w}x{h}")
            return
        if rw.get("clipped") or rw["width"] > w or rw["height"] > h:
            warn(
                f"window {wid} kept size {rw['width']}x{rw['height']} "
                "(still clipped; app may ignore X11 resize)"
            )
            print(f"fitted {wid} -> {rw['x']},{rw['y']} {rw['width']}x{rw['height']} [still clipped]")
        else:
            print(f"fitted {wid} -> {rw['x']},{rw['y']} {rw['width']}x{rw['height']}")
        return
    if len(args) != 5:
        die("usage: cu movewin <window-id> (<x> <y> <w> <h> | --fit)")
    wid, sx, sy, sw, sh = args
    try:
        x, y, w, h = int(sx), int(sy), int(sw), int(sh)
    except ValueError:
        die(f"movewin geometry must be integers (-1 keeps unchanged): {sx} {sy} {sw} {sh}")
    r = run(["wmctrl", "-i", "-r", wid_hex(wid), "-e", f"0,{x},{y},{w},{h}"], env=iso_env(st))
    if r.returncode != 0:
        die(f"wmctrl failed: {r.stderr.strip()}")
    print(f"moved {wid} -> {x},{y} {w}x{h}")


def cmd_hostls(args: list[str]):
    as_json = False
    for a in args:
        if a == "--json":
            as_json = True
        else:
            die(f"unknown option {a} (usage: cu hostls [--json])")
    r = run(["niri", "msg", "-j", "windows"], timeout=5)
    if r.returncode != 0:
        die(f"niri msg failed: {r.stderr.strip()}")
    try:
        wins = json.loads(r.stdout)
    except json.JSONDecodeError as e:
        die(f"failed to parse niri msg output: {e}")
    if as_json:
        print(json.dumps(wins, ensure_ascii=False))
        return
    if not wins:
        print("(no host windows)")
        return
    for w in wins:
        mark = "*" if w.get("is_focused") else " "
        title = (w.get("title") or "")[:50]
        print(f"{mark} id={w.get('id', ''):<5} ws={w.get('workspace_id')} app={w.get('app_id')} title={title}")


def _cmd_sleep(args: list[str]):
    if len(args) != 1:
        die("usage: sleep <seconds> (0 < s <= 10)")
    sec = parse_positive_float(args[0], "sleep")
    if sec > 10.0:
        die("batch sleep max is 10 seconds")
    time.sleep(sec)
    print(f"slept {sec:g}s")


BATCH_DISPATCH = {
    "sleep": _cmd_sleep,
    "launch": cmd_launch,
    "wait": cmd_wait,
    "ls": cmd_ls,
    "ax": a11y.cmd_ax,
    "act": a11y.cmd_act,
    "shot": vision.cmd_shot,
    "clip": cmd_clip,
    "type": cmd_type,
    "key": cmd_key,
    "move": cmd_move,
    "click": cmd_click,
    "drag": cmd_drag,
    "scroll": cmd_scroll,
    "focus": cmd_focus,
    "close": cmd_close,
    "movewin": cmd_movewin,
}


def _parse_batch_steps(raw: str) -> list[tuple[str, list[str]]]:
    stripped = raw.strip()
    if not stripped:
        return []
    steps: list[tuple[str, list[str]]] = []
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as e:
            die(f"batch JSON parse error: {e}")
        if not isinstance(data, list):
            die("batch JSON root must be an array")
        for idx, item in enumerate(data, 1):
            if isinstance(item, list) and item:
                tokens = [str(x) for x in item]
                steps.append((tokens[0], tokens[1:]))
            elif isinstance(item, dict) and isinstance(item.get("cmd"), str):
                args = item.get("args", [])
                if not isinstance(args, list):
                    die(f"batch step {idx}: args must be an array")
                steps.append((item["cmd"], [str(x) for x in args]))
            else:
                die(f"batch step {idx}: invalid format")
        return steps

    for lineno, line in enumerate(raw.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            tokens = shlex.split(s)
        except ValueError as e:
            die(f"batch line {lineno} parse error: {e}")
        if tokens:
            steps.append((tokens[0], tokens[1:]))
    return steps


def cmd_batch(args: list[str]):
    file_path: Path | None = None
    as_json = False
    i = 0
    while i < len(args):
        if args[i] == "--file":
            if i + 1 >= len(args):
                die("--file requires a value")
            file_path = Path(args[i + 1])
            i += 2
        elif args[i] == "--json":
            as_json = True
            i += 1
        else:
            die(f"unknown option {args[i]} (usage: cu batch [--file PATH] [--json])")

    if file_path is not None:
        if not file_path.is_file():
            die(f"batch file not found: {file_path}")
        raw = file_path.read_text(encoding="utf-8")
    else:
        raw = sys.stdin.read()

    steps = _parse_batch_steps(raw)
    if not steps:
        die("batch has no executable steps")

    results: list[dict] = []

    def fail_step(idx: int, cmd_name: str, msg: str, code: int = 1, partial: str = ""):
        entry: dict = {"step": idx, "cmd": cmd_name, "ok": False, "error": msg}
        if partial:
            entry["output"] = partial
        results.append(entry)
        if as_json:
            print(json.dumps({"ok": False, "failed_step": idx, "steps": results}, ensure_ascii=False))
            sys.exit(code)
        for item in results[:-1]:
            print(f"[{item['step']}] {item['cmd']}: {item['output']}")
        if partial:
            print(f"[{idx}] {cmd_name} (partial): {partial}")
        raise CuError(f"batch failed at step {idx} ({cmd_name}): {msg}", code)

    for idx, (cmd_name, cmd_args) in enumerate(steps, 1):
        fn = BATCH_DISPATCH.get(cmd_name)
        if not fn:
            fail_step(idx, cmd_name, f"unsupported command: {cmd_name}", 2)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                fn(cmd_args)
            out = buf.getvalue().strip()
            results.append({"step": idx, "cmd": cmd_name, "ok": True, "output": out})
        except CuError as e:
            fail_step(idx, cmd_name, e.msg, e.code, partial=buf.getvalue().strip())
        except Exception as e:
            fail_step(idx, cmd_name, f"unexpected error: {e}", 1, partial=buf.getvalue().strip())

    if as_json:
        print(json.dumps({"ok": True, "steps": results}, ensure_ascii=False))
        return
    for item in results:
        print(f"[{item['step']}] {item['cmd']}: {item['output']}")
