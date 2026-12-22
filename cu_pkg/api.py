"""Thin Python Code Mode API (`Session`) and `cu-headless run` entry point."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

from . import a11y, desktop, input_ops, vision
from .core import (
    DEFAULT_MAX_NODES,
    DEFAULT_SIZE,
    CuError,
    CuTimeoutError,
    die,
    list_windows,
    load_state,
    parse_size,
    paths,
    require_state,
    resolve_target_session,
    session_health,
    validate_session,
    warn,
)


class _NoSession:
    """Proxy bound to `s` in `cu-headless run` when no unambiguous active session exists."""

    def __init__(self, reason: str):
        object.__setattr__(self, "_reason", reason)

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"<NoSession: {object.__getattribute__(self, '_reason')}>"

    def __getattr__(self, name: str):
        reason = object.__getattribute__(self, "_reason")
        die(f"no pre-bound session `s` when accessing s.{name}: {reason}; call Session.start() or pass -s <name>")


def _capture_stdout(fn, args: list[str]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(args)
    return buf.getvalue().strip()


class Session:
    """In-process handle bound to a single isolated headless desktop session (single-threaded)."""

    def __init__(self, name: str, *, auto_stop: bool = False):
        self.name = validate_session(name)
        self.auto_stop = auto_stop

    @contextlib.contextmanager
    def _scoped(self):
        # Mutates process-wide CU_SESSION; use separate processes for concurrent sessions
        prev = os.environ.get("CU_SESSION")
        os.environ["CU_SESSION"] = self.name
        try:
            yield
        finally:
            if prev is None:
                os.environ.pop("CU_SESSION", None)
            else:
                os.environ["CU_SESSION"] = prev

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.auto_stop:
            try:
                self.stop(purge=True)
            except Exception as e:
                warn(f"auto_stop failed for session {self.name!r}: {e}")
        return False

    @classmethod
    def start(
        cls,
        name: str | None = None,
        *,
        size: str | None = None,
        display: str | None = None,
        a11y_enabled: bool | None = None,
        allow_no_auth: bool = False,
        auto_stop: bool = False,
    ) -> "Session":
        if name is not None:
            validate_session(name)
        explicit_flags: set[str] = set()
        if size is not None:
            explicit_flags.add("size")
        if display is not None:
            explicit_flags.add("display")
        if a11y_enabled is not None:
            explicit_flags.add("a11y" if a11y_enabled else "no_a11y")
        if allow_no_auth:
            explicit_flags.add("allow_no_auth")
        res = desktop.start_session(
            name=name,
            display=display,
            size=parse_size(size) if size is not None else DEFAULT_SIZE,
            enable_a11y=True if a11y_enabled is None else a11y_enabled,
            allow_no_auth=allow_no_auth,
            explicit_flags=explicit_flags,
        )
        return cls(res["session"], auto_stop=auto_stop)

    @classmethod
    def connect(cls, name: str | None = None) -> "Session":
        if name is not None:
            return cls(name)
        sess = resolve_target_session()
        assert sess is not None
        return cls(sess)

    def status(self) -> dict:
        with self._scoped():
            st = load_state(self.name)
            if not st:
                return {"session": self.name, "running": False, "healthy": False, "dead": []}
            h = session_health(st)
            return {
                "session": self.name,
                "running": h["any_alive"],
                "healthy": h["healthy"],
                "dead": h["dead"],
                "display": st.get("display"),
                "width": st.get("width"),
                "height": st.get("height"),
                "a11y": bool(st.get("a11y") and h["a11y_alive"]),
                "auth": "xauth" if st.get("xauth_file") else "ac",
            }

    def stop(self, *, purge: bool = False) -> None:
        with self._scoped():
            desktop._stop_session(self.name, purge=purge)

    def launch(
        self,
        cmd: list[str] | str,
        *,
        wait: bool = True,
        timeout: float = 10.0,
        cwd: str | None = None,
        shell: bool = False,
        env: dict[str, str] | None = None,
        env_file: str | None = None,
        inherit_env: list[str] | None = None,
        audio: str | None = None,
    ) -> dict:
        cmd_args = [cmd] if isinstance(cmd, str) else [str(x) for x in cmd]
        merged_env = input_ops.merge_launch_env(
            inherit_patterns=inherit_env,
            env_files=[Path(env_file)] if env_file is not None else None,
            audio_mode=audio,
            extra_env=env,
        )
        with self._scoped():
            return input_ops.launch_app(
                cmd_args,
                wait_win=wait,
                timeout=timeout,
                cwd=cwd,
                use_shell=shell,
                extra_env=merged_env,
            )

    def ls(self) -> list[dict]:
        with self._scoped():
            st = require_state()
            rows, _ = list_windows(st)
            return rows

    def ax(
        self,
        *,
        app: str | None = None,
        window: str | None = None,
        depth: int = 16,
        max_nodes: int = DEFAULT_MAX_NODES,
        interactive: bool = False,
        show_all: bool = False,
        diff: bool = False,
    ) -> dict:
        with self._scoped():
            st = require_state()
            prev_data = None
            if diff:
                fp = paths(self.name).ax_cache_file
                if fp.exists():
                    try:
                        cand = json.loads(fp.read_text(encoding="utf-8"))
                        if cand.get("display") == st.get("display"):
                            prev_data = cand
                    except Exception:
                        prev_data = None
            data = a11y.collect_ax_tree(
                st,
                app_pattern=app,
                window_pattern=window,
                max_depth=depth,
                max_nodes=max_nodes,
                interactive_only=interactive,
                show_all=show_all,
                save_cache=True,
            )
            if diff:
                return a11y.compute_ax_diff(prev_data, data, interactive_only=interactive)
            return data

    def wait_ax(
        self,
        pattern: str,
        *,
        app: str | None = None,
        window: str | None = None,
        interactive: bool = False,
        timeout: float = 10.0,
        interval: float = 0.25,
        raise_on_timeout: bool = True,
    ) -> list[dict]:
        with self._scoped():
            st = require_state()
            try:
                return a11y.wait_ax(
                    st,
                    pattern,
                    app_pattern=app,
                    window_pattern=window,
                    interactive_only=interactive,
                    timeout=timeout,
                    interval=interval,
                )
            except CuTimeoutError:
                if raise_on_timeout:
                    raise
                return []

    def wait_window(
        self,
        pattern: str | None = None,
        *,
        pid: int | None = None,
        timeout: float = 10.0,
        interval: float = 0.25,
    ) -> dict:
        with self._scoped():
            return input_ops.wait_window(
                pattern=pattern,
                target_pid=pid,
                timeout=timeout,
                interval=interval,
            )

    def wait_stable(self, *, timeout: float = 5.0, interval: float = 0.25, crop: str | None = None) -> float:
        with self._scoped():
            st = require_state()
            return vision.wait_screen_stable(st, timeout=timeout, interval=interval, crop=crop)

    def wait_pixel_change(self, *, timeout: float = 10.0, interval: float = 0.25, crop: str | None = None) -> float:
        with self._scoped():
            st = require_state()
            return vision.wait_pixel_change(st, timeout=timeout, interval=interval, crop=crop)

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        ref: int | None = None,
        text: str | None = None,
        nth: int | None = None,
        button: str = "left",
        count: int = 1,
        double: bool = False,
    ) -> str:
        args: list[str] = ["--button", button]
        if double:
            args.append("--double")
        elif count != 1:
            args.extend(["--count", str(count)])
        if ref is not None:
            args.extend(["--ref", str(ref)])
        elif text is not None:
            args.extend(["--text", text])
            if nth is not None:
                args.extend(["--nth", str(nth)])
        elif x is not None and y is not None:
            args.extend([str(x), str(y)])
        else:
            die("click requires (x, y), ref=, or text=")
        with self._scoped():
            return _capture_stdout(input_ops.cmd_click, args)

    def act(self, ref: int, action: str | None = None) -> str:
        args = [str(ref)] + ([action] if action is not None else [])
        with self._scoped():
            return _capture_stdout(a11y.cmd_act, args)

    def move(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        ref: int | None = None,
        text: str | None = None,
        nth: int | None = None,
    ) -> str:
        args: list[str] = []
        if ref is not None:
            args.extend(["--ref", str(ref)])
        elif text is not None:
            args.extend(["--text", text])
            if nth is not None:
                args.extend(["--nth", str(nth)])
        elif x is not None and y is not None:
            args.extend([str(x), str(y)])
        else:
            die("move requires (x, y), ref=, or text=")
        with self._scoped():
            return _capture_stdout(input_ops.cmd_move, args)

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, button: str = "left", steps: int = 10) -> str:
        with self._scoped():
            return _capture_stdout(
                input_ops.cmd_drag,
                [str(x1), str(y1), str(x2), str(y2), "--button", button, "--steps", str(steps)],
            )

    def scroll(self, dy: int | float, dx: int | float = 0, *, at: tuple[int, int] | None = None) -> str:
        args = [str(dy)]
        if dx:
            args.append(str(dx))
        if at is not None:
            args.extend(["--at", f"{at[0]},{at[1]}"])
        with self._scoped():
            return _capture_stdout(input_ops.cmd_scroll, args)

    def type(self, text: str, *, paste: bool | None = None, paste_key: str | None = None, enter: bool = False) -> str:
        args: list[str] = []
        if paste is True:
            args.append("--paste")
        elif paste is False:
            args.append("--no-paste")
        if paste_key is not None:
            args.extend(["--paste-key", paste_key])
        if enter:
            args.append("--enter")
        args.extend(["--", text])
        with self._scoped():
            return _capture_stdout(input_ops.cmd_type, args)

    def key(self, *combos: str) -> str:
        if not combos:
            die("key requires at least one combo")
        with self._scoped():
            return _capture_stdout(input_ops.cmd_key, list(combos))

    def focus(
        self,
        window_id: int | str | None = None,
        *,
        ref: int | None = None,
        text: str | None = None,
        nth: int | None = None,
    ) -> str:
        args: list[str] = []
        if ref is not None:
            args.extend(["--ref", str(ref)])
        elif text is not None:
            args.extend(["--text", text])
            if nth is not None:
                args.extend(["--nth", str(nth)])
        elif window_id is not None:
            args.append(str(window_id))
        else:
            die("focus requires window_id, ref=, or text=")
        with self._scoped():
            return _capture_stdout(input_ops.cmd_focus, args)

    def close(self, window_id: int | str) -> str:
        with self._scoped():
            return _capture_stdout(input_ops.cmd_close, [str(window_id)])

    def movewin(self, window_id: int | str, x: int, y: int, w: int, h: int) -> str:
        with self._scoped():
            return _capture_stdout(input_ops.cmd_movewin, [str(window_id), str(x), str(y), str(w), str(h)])

    def fitwin(self, window_id: int | str) -> str:
        with self._scoped():
            return _capture_stdout(input_ops.cmd_movewin, [str(window_id), "--fit"])

    def clip_get(self) -> str:
        with self._scoped():
            st = require_state()
            return input_ops.clip_get(st)

    def clip_set(self, text: str) -> None:
        with self._scoped():
            st = require_state()
            input_ops.clip_set(st, text)

    def shot(
        self,
        *,
        out: str | None = None,
        window: int | str | None = None,
        crop: str | None = None,
        scale: float | None = None,
        grid: int | bool = False,
        diff: bool = False,
        diff_against: str | None = None,
        no_baseline: bool = False,
        pad: int | None = None,
    ) -> str:
        args: list[str] = []
        if out is not None:
            args.extend(["-o", out])
        if window is not None:
            args.extend(["--window", str(window)])
        if crop is not None:
            args.extend(["--crop", crop])
        if scale is not None:
            args.extend(["--scale", str(scale)])
        if diff:
            args.append("--diff")
        if diff_against is not None:
            args.extend(["--diff-against", diff_against])
        if no_baseline:
            args.append("--no-baseline")
        if pad is not None:
            args.extend(["--pad", str(pad)])
        if grid is True:
            args.append("--grid")
        elif isinstance(grid, int) and grid:
            args.extend(["--grid", str(grid)])
        with self._scoped():
            return _capture_stdout(vision.cmd_shot, args)


def cmd_run(args: list[str]):
    """Execute a Python Code Mode script with `Session`, `CuError`, and active `s` pre-bound."""
    if len(args) > 1 or (args and args[0].startswith("-") and args[0] != "-"):
        die("usage: cu-headless run [SCRIPT|-]  (executes trusted local Python; not a sandbox)")
    if not args or args[0] == "-":
        if not args and sys.stdin.isatty():
            die("usage: cu-headless run [SCRIPT|-]")
        src = sys.stdin.read()
        filename = "<cu-run>"
    else:
        script_path = Path(args[0])
        if not script_path.is_file():
            die(f"script not found: {script_path}")
        src = script_path.read_text(encoding="utf-8")
        filename = str(script_path)

    if not src.strip():
        die("empty script")

    no_sess_reason = "no active headless sessions"
    try:
        sess_name = resolve_target_session(allow_none=True)
    except CuError as e:
        warn(f"no pre-bound session `s`: {e.msg}")
        no_sess_reason = e.msg
        sess_name = None
    ns: dict = {
        "__name__": "__main__",
        "__file__": filename,
        "Session": Session,
        "CuError": CuError,
        "s": Session(sess_name) if sess_name else _NoSession(no_sess_reason),
    }
    exec(compile(src, filename, "exec"), ns)
